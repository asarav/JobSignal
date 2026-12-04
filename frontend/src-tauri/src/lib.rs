//! Lodestar Tauri shell and Python worker supervisor.
//!
//! The Rust layer is a transport boundary, not a business layer. It:
//!
//! - spawns the Python worker (`python -m app.worker.main --data-dir <path>`),
//! - forwards `worker_request` / `worker_shutdown` from the webview,
//! - streams worker events on `worker://event`,
//! - enforces the allowlist generated from `schemas/ipc/methods.json`,
//! - restarts a crashed worker with exponential backoff (max 5 restarts in
//!   5 minutes).
//!
//! It never opens SQLite and never interprets payloads.

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tauri::{AppHandle, Emitter, Manager, RunEvent, State};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, ChildStdout, Command};
use tokio::sync::{mpsc, oneshot, watch, Mutex, Notify};

mod allowlist {
    include!(concat!(env!("OUT_DIR"), "/allowlist.rs"));
}

pub use allowlist::{ALLOWED_METHODS, FORBIDDEN_PREFIXES, METHOD_TIMEOUTS, PROTOCOL_VERSION};

/// Maximum NDJSON line accepted from the worker (8 MB, spec §15.1).
pub const MAX_LINE_BYTES: usize = 8 * 1024 * 1024;
/// How long a request waits for `worker.ready` / a worker restart.
///
/// A cold start opens an archive of tens of thousands of postings: the schema
/// migrations, the WAL replay and the plugin bootstrap routinely take longer
/// than a quarter of a minute before `worker.ready` is printed. A shorter wait
/// answered "worker is not available" for a worker that was still starting.
const READY_TIMEOUT: Duration = Duration::from_secs(60);
/// Fallback response timeout for a method without its own entry.
const REQUEST_TIMEOUT: Duration = Duration::from_secs(60);
const MAX_RESTARTS: usize = 5;
const RESTART_WINDOW: Duration = Duration::from_secs(300);
const BASE_BACKOFF_SECS: u64 = 2;
const MAX_BACKOFF_SECS: u64 = 60;

/// Exponential backoff for the n-th consecutive restart (1-based).
pub fn backoff_delay(attempt: usize) -> Duration {
    let exponent = attempt.saturating_sub(1).min(5) as u32;
    let seconds = BASE_BACKOFF_SECS
        .saturating_mul(1u64 << exponent)
        .min(MAX_BACKOFF_SECS);
    Duration::from_secs(seconds)
}

/// How long the shell waits for one method's response.
///
/// A crawl, a discovery pass or a matching run is not bounded by a single HTTP
/// request, so the wait is per method (declared in the generated catalogue).
/// Timing out while the worker kept going used to report a failure for work
/// that was still running.
pub fn request_timeout(method: &str) -> Duration {
    let seconds = METHOD_TIMEOUTS
        .iter()
        .find(|(name, _)| *name == method)
        .map(|(_, seconds)| *seconds)
        .unwrap_or(REQUEST_TIMEOUT.as_secs());
    Duration::from_secs(seconds.max(1))
}

/// True when `method` may be forwarded to the worker.
pub fn is_allowed(method: &str) -> bool {
    ALLOWED_METHODS.contains(&method)
        && !FORBIDDEN_PREFIXES
            .iter()
            .any(|prefix| method.starts_with(prefix))
}

/// Sliding-window restart budget: at most `max_restarts` restarts inside
/// `window`. Time is passed in so the policy is deterministic under test.
pub struct RestartPolicy {
    max_restarts: usize,
    window: Duration,
    history: Vec<Instant>,
}

impl RestartPolicy {
    pub fn new(max_restarts: usize, window: Duration) -> Self {
        Self {
            max_restarts,
            window,
            history: Vec::new(),
        }
    }

    /// Records an attempt at `now` and returns its 1-based ordinal, or `None`
    /// when the budget is exhausted.
    pub fn attempt(&mut self, now: Instant) -> Option<usize> {
        self.history
            .retain(|instant| now.duration_since(*instant) < self.window);
        if self.history.len() >= self.max_restarts {
            return None;
        }
        self.history.push(now);
        Some(self.history.len())
    }
}

/// The process-wide restart budget from the spec: 5 restarts per 5 minutes.
pub fn default_restart_policy() -> RestartPolicy {
    RestartPolicy::new(MAX_RESTARTS, RESTART_WINDOW)
}

fn error_envelope(request_id: Option<&str>, code: &str, message: &str) -> Value {
    json!({
        "v": PROTOCOL_VERSION,
        "type": "response",
        "id": request_id,
        "ok": false,
        "error": {
            "code": code,
            "message": message,
            "retryable": false,
            "details": {}
        }
    })
}

/// The startup failure a worker stderr line reports, if it reports one.
///
/// The worker writes one structured log line before it exits when it cannot
/// reach `worker.ready`; keeping it lets the shell say what went wrong.
fn startup_failure_from_line(line: &str) -> Option<Value> {
    let value: Value = serde_json::from_str(line).ok()?;
    if value.get("event").and_then(Value::as_str) != Some("worker.startup_failed") {
        return None;
    }
    Some(json!({
        "code": value
            .get("code")
            .and_then(Value::as_str)
            .unwrap_or("internal.unexpected"),
        "message": value
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("the worker failed to start"),
        "hint": value.get("hint").and_then(Value::as_str).unwrap_or(""),
    }))
}

/// What a caller sees when the worker is not serving: the cause if it said
/// one, the generic answer if not.
fn unavailable_envelope_for(request_id: Option<&str>, failure: Option<&Value>) -> Value {
    match failure {
        Some(failure) => startup_failure_envelope(request_id, failure),
        None => not_ready_envelope(request_id),
    }
}

/// The answer a caller gets while the worker has not reported ready yet.
///
/// Nothing failed, the worker is still opening its database, so the answer is
/// retryable: the same request succeeds once `worker.ready` arrives. A
/// reported startup failure carries the worker's own, non-retryable, cause
/// instead.
fn not_ready_envelope(request_id: Option<&str>) -> Value {
    json!({
        "v": PROTOCOL_VERSION,
        "type": "response",
        "id": request_id,
        "ok": false,
        "error": {
            "code": "internal.unexpected",
            "message": "worker is not available",
            "retryable": true,
            "details": {}
        }
    })
}

/// An error envelope carrying the worker's own startup failure.
fn startup_failure_envelope(request_id: Option<&str>, failure: &Value) -> Value {
    let code = failure
        .get("code")
        .and_then(Value::as_str)
        .unwrap_or("internal.unexpected");
    let message = failure
        .get("message")
        .and_then(Value::as_str)
        .unwrap_or("the worker failed to start");
    let hint = failure.get("hint").and_then(Value::as_str).unwrap_or("");
    let text = if hint.is_empty() {
        message.to_string()
    } else {
        format!("{message} {hint}")
    };
    error_envelope(request_id, code, &text)
}

/// Shared handle to the supervisor. Cheap to clone; Tauri manages one.
#[derive(Clone)]
pub struct Supervisor {
    inner: Arc<SupervisorInner>,
}

struct SupervisorInner {
    /// Present in the desktop app; `None` in the headless delete test.
    app: Option<AppHandle>,
    data_dir: PathBuf,
    /// Test-only override so the harness can launch the frozen sidecar.
    worker_override: Option<PathBuf>,
    /// Last worker PID, kept after exit so the harness can prove it is gone.
    last_child_pid: AtomicU32,
    allowlist: HashSet<&'static str>,
    /// Writer channel for the currently running worker, if any.
    outbound: Mutex<Option<mpsc::Sender<Vec<u8>>>>,
    /// Requests awaiting a response, keyed by request id.
    pending: Mutex<std::collections::HashMap<String, oneshot::Sender<Value>>>,
    ready: watch::Sender<bool>,
    stopping: AtomicBool,
    /// Set by ``delete_all_data``; the supervisor wipes the data directory
    /// after the worker exits, then starts a fresh worker.
    wipe_requested: AtomicBool,
    wipe_failed: AtomicBool,
    restart_done: Notify,
    restart_policy: Mutex<RestartPolicy>,
    /// The structured reason the worker last failed to start, if it reported
    /// one. Filled from its stderr log so a request made before
    /// `worker.ready` answers with the cause instead of "worker is not
    /// available".
    startup_failure: std::sync::Mutex<Option<Value>>,
}

impl Supervisor {
    fn new(app: AppHandle, data_dir: PathBuf) -> Self {
        Self::build(Some(app), data_dir, None)
    }

    fn build(app: Option<AppHandle>, data_dir: PathBuf, worker_override: Option<PathBuf>) -> Self {
        let (ready, _) = watch::channel(false);
        Self {
            inner: Arc::new(SupervisorInner {
                app,
                data_dir,
                worker_override,
                last_child_pid: AtomicU32::new(0),
                allowlist: ALLOWED_METHODS.iter().copied().collect(),
                outbound: Mutex::new(None),
                pending: Mutex::new(std::collections::HashMap::new()),
                ready,
                stopping: AtomicBool::new(false),
                wipe_requested: AtomicBool::new(false),
                wipe_failed: AtomicBool::new(false),
                restart_done: Notify::new(),
                restart_policy: Mutex::new(default_restart_policy()),
                startup_failure: std::sync::Mutex::new(None),
            }),
        }
    }

    /// Headless constructor used by `tests/delete_all_data_e2e.rs`.
    #[doc(hidden)]
    pub fn headless_for_test(data_dir: PathBuf, worker: PathBuf) -> Self {
        Self::build(None, data_dir, Some(worker))
    }

    /// Directory the worker stores its data in; openable files must live here.
    pub fn data_dir(&self) -> &Path {
        &self.inner.data_dir
    }

    /// Spawn the supervisor loop on the Tauri runtime.
    fn start(self) {
        tauri::async_runtime::spawn(async move { self.supervise().await });
    }

    async fn supervise(&self) {
        loop {
            if self.inner.stopping.load(Ordering::SeqCst) {
                break;
            }
            let reason = self.run_once().await;
            self.inner.ready.send_replace(false);
            if self.inner.stopping.load(Ordering::SeqCst) {
                if self.inner.wipe_requested.swap(false, Ordering::SeqCst) {
                    match wipe_data_dir(&self.inner.data_dir) {
                        Ok(()) => {
                            self.inner.stopping.store(false, Ordering::SeqCst);
                            self.inner.restart_done.notify_waiters();
                            log::warn!(
                                "all local data deleted; worker restarting on a fresh database"
                            );
                            continue;
                        }
                        Err(error) => {
                            log::error!("failed to delete local data: {error}");
                            self.inner.wipe_failed.store(true, Ordering::SeqCst);
                            self.inner.restart_done.notify_waiters();
                        }
                    }
                }
                break;
            }
            log::warn!("worker exited ({reason}); evaluating restart policy");

            let attempt = self.record_restart().await;
            match attempt {
                Some(n) => {
                    let delay = backoff_delay(n);
                    log::warn!(
                        "restarting worker in {:?} (restart {} of {} within {:?})",
                        delay,
                        n,
                        MAX_RESTARTS,
                        RESTART_WINDOW
                    );
                    tokio::time::sleep(delay).await;
                }
                None => {
                    log::error!(
                        "worker crash loop: {} restarts within {:?}; giving up",
                        MAX_RESTARTS,
                        RESTART_WINDOW
                    );
                    // A caller waiting on a restart can no longer be served:
                    // give it this cause instead of a retryable "not ready"
                    // answer that would retry against a supervisor that has
                    // already stopped.
                    if let Ok(mut slot) = self.inner.startup_failure.lock() {
                        *slot = Some(json!({
                            "code": "internal.unexpected",
                            "message": format!(
                                "the worker stopped {MAX_RESTARTS} times within {:?}",
                                RESTART_WINDOW
                            ),
                            "hint": "open Diagnostics for the worker log, then restart the app",
                        }));
                    }
                    break;
                }
            }
        }
        self.inner.ready.send_replace(false);
    }

    /// Records a restart and returns its 1-based ordinal, or `None` when the
    /// restart budget is exhausted.
    async fn record_restart(&self) -> Option<usize> {
        self.inner
            .restart_policy
            .lock()
            .await
            .attempt(Instant::now())
    }

    /// Runs one worker process until it exits.
    async fn run_once(&self) -> String {
        let mut child =
            match spawn_worker(&self.inner.data_dir, self.inner.worker_override.as_deref()) {
                Ok(child) => child,
                Err(error) => return format!("spawn failed: {error}"),
            };
        self.inner
            .last_child_pid
            .store(child.id().unwrap_or(0), Ordering::SeqCst);
        let stdin = match child.stdin.take() {
            Some(stdin) => stdin,
            None => return "worker stdin unavailable".to_string(),
        };
        let stdout = match child.stdout.take() {
            Some(stdout) => stdout,
            None => return "worker stdout unavailable".to_string(),
        };
        if let Some(stderr) = child.stderr.take() {
            tape_stderr(stderr, self.inner.clone());
        }

        let (tx, rx) = mpsc::channel::<Vec<u8>>(64);
        *self.inner.outbound.lock().await = Some(tx);
        let writer = tauri::async_runtime::spawn(write_loop(stdin, rx));

        let exit_reason = self.read_loop(stdout).await;

        *self.inner.outbound.lock().await = None;
        drop(writer);
        // Pending requests are dropped so callers observe worker unavailability.
        self.inner.pending.lock().await.clear();
        let _ = child.kill().await;
        let _ = child.wait().await;
        exit_reason
    }

    async fn read_loop(&self, stdout: ChildStdout) -> String {
        let mut lines = BufReader::new(stdout).lines();
        loop {
            match lines.next_line().await {
                Ok(Some(line)) => {
                    if line.len() > MAX_LINE_BYTES {
                        log::warn!("dropping worker line larger than {MAX_LINE_BYTES} bytes");
                        continue;
                    }
                    if line.trim().is_empty() {
                        continue;
                    }
                    let value: Value = match serde_json::from_str(&line) {
                        Ok(value) => value,
                        Err(error) => {
                            log::warn!("invalid worker NDJSON: {error}");
                            continue;
                        }
                    };
                    self.handle_worker_value(value).await;
                }
                Ok(None) => return "stdout closed".to_string(),
                Err(error) => return format!("stdout read error: {error}"),
            }
        }
    }

    async fn handle_worker_value(&self, value: Value) {
        match value.get("type").and_then(Value::as_str) {
            Some("response") => {
                let id = value
                    .get("id")
                    .and_then(Value::as_str)
                    .map(ToOwned::to_owned);
                if let Some(id) = id {
                    if let Some(sender) = self.inner.pending.lock().await.remove(&id) {
                        let _ = sender.send(value);
                    }
                }
            }
            Some("event") => {
                if value.get("topic").and_then(Value::as_str) == Some("worker.ready") {
                    // A restarted worker that now serves clears the previous
                    // failure; otherwise a later hiccup would report a stale
                    // schema error.
                    if let Ok(mut slot) = self.inner.startup_failure.lock() {
                        *slot = None;
                    }
                    self.inner.ready.send_replace(true);
                }
                if let Some(app) = &self.inner.app {
                    if let Err(error) = app.emit("worker://event", &value) {
                        log::warn!("failed to emit worker event: {error}");
                    }
                }
            }
            _ => {}
        }
    }

    async fn wait_ready(&self) -> bool {
        if *self.inner.ready.borrow() {
            return true;
        }
        let mut receiver = self.inner.ready.subscribe();
        tokio::time::timeout(READY_TIMEOUT, async {
            loop {
                if *receiver.borrow_and_update() {
                    return true;
                }
                if receiver.changed().await.is_err() {
                    return false;
                }
            }
        })
        .await
        .unwrap_or(false)
    }

    /// Send one request envelope and return the worker's response envelope.
    async fn request(&self, method: &str, params: Value) -> Value {
        let request_id = uuid::Uuid::new_v4().to_string();

        if !self.inner.allowlist.contains(method) || !is_allowed(method) {
            return error_envelope(
                Some(&request_id),
                "not_found",
                &format!("method not allowed: {method}"),
            );
        }
        if !self.wait_ready().await {
            return self.unavailable_envelope(Some(&request_id));
        }

        let Some(sender) = self.inner.outbound.lock().await.clone() else {
            return self.unavailable_envelope(Some(&request_id));
        };

        let envelope = json!({
            "v": PROTOCOL_VERSION,
            "type": "request",
            "id": request_id,
            "method": method,
            "params": params,
            "meta": {},
        });
        let mut line = match serde_json::to_vec(&envelope) {
            Ok(line) => line,
            Err(error) => {
                return error_envelope(
                    Some(&request_id),
                    "internal.unexpected",
                    &format!("failed to encode request: {error}"),
                );
            }
        };
        line.push(b'\n');

        let (tx, rx) = oneshot::channel();
        self.inner
            .pending
            .lock()
            .await
            .insert(request_id.clone(), tx);
        if sender.send(line).await.is_err() {
            self.inner.pending.lock().await.remove(&request_id);
            return error_envelope(
                Some(&request_id),
                "internal.unexpected",
                "worker stdin is closed",
            );
        }

        match tokio::time::timeout(request_timeout(method), rx).await {
            Ok(Ok(value)) => value,
            Ok(Err(_)) => error_envelope(
                Some(&request_id),
                "internal.unexpected",
                "worker restarted before responding",
            ),
            Err(_) => {
                self.inner.pending.lock().await.remove(&request_id);
                error_envelope(
                    Some(&request_id),
                    "task.timeout",
                    "worker request timed out",
                )
            }
        }
    }

    /// The envelope a caller sees when the worker is not (yet) serving.
    ///
    /// When the worker reported why it could not start, that cause and its
    /// hint travel to the UI; otherwise this is the old generic answer.
    fn unavailable_envelope(&self, request_id: Option<&str>) -> Value {
        let failure = self
            .inner
            .startup_failure
            .lock()
            .ok()
            .and_then(|slot| slot.clone());
        unavailable_envelope_for(request_id, failure.as_ref())
    }

    async fn shutdown(&self) {
        // Mark stopping first so the supervisor never restarts a worker that
        // exits because we asked it to.
        self.inner.stopping.store(true, Ordering::SeqCst);
        let _ = self.request("system.shutdown", json!({})).await;
        *self.inner.outbound.lock().await = None;
        // The response above came from the worker that is now exiting; a
        // caller must not observe its stale ready flag as the restarted one.
        self.inner.ready.send_replace(false);
    }

    /// Delete every local file after the worker has exited, then restart it.
    ///
    /// The worker owns the SQLite database, so deletion happens only after the
    /// supervisor observed it exit. Only the configured data directory is
    /// touched.
    async fn delete_all_data(&self, confirm: &str) -> Result<(), String> {
        if !valid_delete_confirmation(confirm) {
            return Err("type DELETE exactly to confirm deleting all local data".to_string());
        }
        let notified = self.inner.restart_done.notified();
        self.inner.wipe_failed.store(false, Ordering::SeqCst);
        self.inner.wipe_requested.store(true, Ordering::SeqCst);
        self.shutdown().await;
        match tokio::time::timeout(Duration::from_secs(45), notified).await {
            Ok(()) => {
                if self.inner.wipe_failed.load(Ordering::SeqCst) {
                    return Err(
                        "some local files could not be deleted; see the worker log".to_string()
                    );
                }
                // Success means the fresh worker is actually serving again,
                // not merely that the files were removed. A restart that never
                // reaches `worker.ready` must be reported, not hidden.
                match tokio::time::timeout(Duration::from_secs(60), self.wait_ready()).await {
                    Ok(true) => Ok(()),
                    _ => Err(
                        "local data was deleted, but the worker did not restart; reopen the app"
                            .to_string(),
                    ),
                }
            }
            Err(_) => {
                self.inner.wipe_requested.store(false, Ordering::SeqCst);
                Err("the worker did not stop in time; no data was deleted".to_string())
            }
        }
    }

    // The delete-all-data end-to-end harness lives in an integration test so
    // its test binary can carry the Common Controls manifest without adding a
    // second manifest resource to the application binary.
    #[doc(hidden)]
    pub fn spawn_for_test(self) -> tokio::task::JoinHandle<()> {
        tokio::spawn(async move { self.supervise().await })
    }

    #[doc(hidden)]
    pub async fn wait_ready_for_test(&self) -> bool {
        self.wait_ready().await
    }

    #[doc(hidden)]
    pub async fn request_for_test(&self, method: &str, params: Value) -> Value {
        self.request(method, params).await
    }

    #[doc(hidden)]
    pub fn last_child_pid_for_test(&self) -> u32 {
        self.inner.last_child_pid.load(Ordering::SeqCst)
    }

    #[doc(hidden)]
    pub async fn delete_all_data_for_test(&self, confirm: &str) -> Result<(), String> {
        self.delete_all_data(confirm).await
    }

    #[doc(hidden)]
    pub async fn shutdown_for_test(&self) {
        self.shutdown().await;
    }
}

/// The deletion confirmation is exact, not a truthy string.
pub fn valid_delete_confirmation(value: &str) -> bool {
    value.trim() == "DELETE"
}

/// Remove every entry inside ``directory`` but keep the directory itself.
/// Symlinks are removed as links, never followed.
pub fn wipe_data_dir(directory: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(directory)?;
    for entry in std::fs::read_dir(directory)? {
        let path = entry?.path();
        let metadata = std::fs::symlink_metadata(&path)?;
        if metadata.file_type().is_dir() {
            std::fs::remove_dir_all(&path)?;
        } else {
            std::fs::remove_file(&path)?;
        }
    }
    Ok(())
}

impl SupervisorInner {
    // Reserved for future per-supervisor helpers.
}

async fn write_loop(mut stdin: ChildStdin, mut receiver: mpsc::Receiver<Vec<u8>>) {
    while let Some(line) = receiver.recv().await {
        if let Err(error) = stdin.write_all(&line).await {
            log::warn!("worker stdin write failed: {error}");
            break;
        }
        if let Err(error) = stdin.flush().await {
            log::warn!("worker stdin flush failed: {error}");
            break;
        }
    }
}

fn tape_stderr(stderr: tokio::process::ChildStderr, inner: Arc<SupervisorInner>) {
    tauri::async_runtime::spawn(async move {
        let mut lines = BufReader::new(stderr).lines();
        while let Ok(Some(line)) = lines.next_line().await {
            if let Some(failure) = startup_failure_from_line(&line) {
                if let Ok(mut slot) = inner.startup_failure.lock() {
                    *slot = Some(failure);
                }
            }
            // The worker already emits JSON lines; pass them through to the
            // Rust log so the desktop log file is the single sink.
            log::info!("worker: {line}");
        }
    });
}

/// Locates the Python source tree for development runs.
///
/// In a packaged build the worker ships next to the binary, so there is no
/// repository root; the installed package is used instead. During `tauri dev`
/// the shell's cwd is `frontend/src-tauri`, so the supervisor must add the
/// repository root to `PYTHONPATH` explicitly.
pub fn repo_root() -> Option<PathBuf> {
    if let Ok(explicit) = std::env::var("LODESTAR_REPO_ROOT") {
        let path = PathBuf::from(explicit);
        return path.is_dir().then_some(path);
    }
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let root = manifest.parent()?.parent()?.to_path_buf();
    root.join("app").is_dir().then_some(root)
}

#[cfg(windows)]
const SIDECAR_NAME: &str = "lodestar-worker.exe";
#[cfg(not(windows))]
const SIDECAR_NAME: &str = "lodestar-worker";

/// Find the sidecar that Tauri copied next to the application binary.
///
/// The bundler normally strips the target triple, but accepting a suffixed
/// name as well keeps release builds from depending on that detail.
fn find_sidecar_in(directory: &Path) -> Option<PathBuf> {
    let exact = directory.join(SIDECAR_NAME);
    if exact.is_file() {
        return Some(exact);
    }
    let mut matches: Vec<PathBuf> = std::fs::read_dir(directory)
        .ok()?
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|path| {
            path.is_file()
                && path
                    .file_name()
                    .and_then(|name| name.to_str())
                    .is_some_and(|name| name.starts_with("lodestar-worker-"))
        })
        .collect();
    matches.sort();
    matches.into_iter().next()
}

fn sidecar_path() -> Option<PathBuf> {
    let executable = std::env::current_exe().ok()?;
    find_sidecar_in(executable.parent()?)
}

fn spawn_sidecar(path: &Path, data_dir: &Path) -> std::io::Result<Child> {
    log::info!(
        "spawning bundled worker: {} --data-dir {} (cwd {})",
        path.display(),
        data_dir.display(),
        data_dir.display()
    );
    let mut command = Command::new(path);
    command
        .arg("--data-dir")
        .arg(data_dir)
        .current_dir(data_dir)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .kill_on_drop(true);
    hide_console(&mut command);
    command.spawn()
}

/// Keep a console-subsystem child from opening its own console window.
///
/// The app itself is a GUI process on Windows, so an unadorned spawn of the
/// Python worker (or its frozen sidecar) allocates a visible command prompt in
/// addition to the app.  `CREATE_NO_WINDOW` suppresses it; stdin/stdout/stderr
/// stay piped exactly as before.
#[cfg(windows)]
fn hide_console(command: &mut Command) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    command.as_std_mut().creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(windows))]
fn hide_console(_command: &mut Command) {}

fn spawn_worker(data_dir: &Path, worker_override: Option<&Path>) -> std::io::Result<Child> {
    if let Some(worker) = worker_override {
        return spawn_sidecar(worker, data_dir);
    }
    // `tauri dev` may copy the external binary next to the debug executable.
    // Prefer live Python there so worker edits take effect; release bundles
    // always prefer the frozen sidecar and never fall back to the host PATH.
    let force_sidecar = std::env::var("LODESTAR_USE_SIDECAR").is_ok_and(|value| value == "1");
    if let Some(sidecar) = sidecar_path() {
        if !cfg!(debug_assertions) || force_sidecar {
            return spawn_sidecar(&sidecar, data_dir);
        }
    }

    // Development and explicitly configured source runs use the interpreter.
    // A release bundle without its sidecar must fail loudly instead of
    // silently finding an unrelated Python installation on the user's PATH.
    let explicit = std::env::var_os("LODESTAR_PYTHON").is_some()
        || std::env::var_os("LODESTAR_REPO_ROOT").is_some();
    if !cfg!(debug_assertions) && !explicit {
        return Err(std::io::Error::new(
            std::io::ErrorKind::NotFound,
            "bundled worker lodestar-worker is missing next to the application binary",
        ));
    }

    let python = std::env::var("LODESTAR_PYTHON").unwrap_or_else(|_| "python".to_string());
    let mut command = Command::new(&python);
    command
        .arg("-m")
        .arg("app.worker.main")
        .arg("--data-dir")
        .arg(data_dir)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .kill_on_drop(true);
    hide_console(&mut command);

    if let Some(root) = repo_root() {
        let mut paths = vec![root.clone()];
        if let Ok(existing) = std::env::var("PYTHONPATH") {
            if !existing.is_empty() {
                paths.push(PathBuf::from(existing));
            }
        }
        if let Ok(joined) = std::env::join_paths(paths) {
            command.env("PYTHONPATH", joined);
        }
        command.current_dir(&root);
        log::info!(
            "spawning source worker: {python} -m app.worker.main --data-dir {} (cwd {})",
            data_dir.display(),
            root.display()
        );
    } else {
        log::info!(
            "spawning source worker: {python} -m app.worker.main --data-dir {}",
            data_dir.display()
        );
    }
    command.spawn()
}

fn data_dir(app: &AppHandle) -> PathBuf {
    if let Ok(explicit) = std::env::var("LODESTAR_DATA_DIR") {
        return PathBuf::from(explicit);
    }
    app.path()
        .app_data_dir()
        .unwrap_or_else(|_| PathBuf::from("."))
        .join("worker")
}

/// Resolves `candidate` and refuses anything outside `root` (resume copies
/// live under the worker data dir, so no other path may be opened).
fn resolve_inside(root: &Path, candidate: &Path) -> Result<PathBuf, String> {
    let root = root
        .canonicalize()
        .map_err(|error| format!("data directory unavailable: {error}"))?;
    let resolved = candidate
        .canonicalize()
        .map_err(|error| format!("file unavailable: {error}"))?;
    if !resolved.starts_with(&root) {
        return Err("refusing to open a file outside the app data directory".to_string());
    }
    Ok(resolved)
}

/// Opens a stored resume copy in the OS default application.
#[tauri::command]
fn open_original_file(state: State<'_, Supervisor>, path: String) -> Result<(), String> {
    let resolved = resolve_inside(state.data_dir(), Path::new(&path))?;
    tauri_plugin_opener::open_path(resolved.to_string_lossy().to_string(), None::<&str>)
        .map_err(|error| format!("could not open the file: {error}"))
}

/// Only ordinary web pages may be handed to the system browser.
fn is_external_url(url: &str) -> bool {
    let value = url.trim();
    value.starts_with("https://") || value.starts_with("http://")
}

/// Opens a job posting in the user's default browser (never inside the app).
#[tauri::command]
fn open_external_url(url: String) -> Result<(), String> {
    if !is_external_url(&url) {
        return Err("refusing to open a non-http(s) url".to_string());
    }
    tauri_plugin_opener::open_url(url.trim(), None::<&str>)
        .map_err(|error| format!("could not open the url: {error}"))
}

#[tauri::command]
async fn worker_request(
    state: State<'_, Supervisor>,
    method: String,
    params: Option<Value>,
) -> Result<Value, String> {
    Ok(state
        .request(&method, params.unwrap_or_else(|| json!({})))
        .await)
}

#[tauri::command]
async fn worker_shutdown(state: State<'_, Supervisor>) -> Result<Value, String> {
    state.shutdown().await;
    Ok(json!({ "ok": true }))
}

/// Delete all local data, then restart the worker on a fresh database.
/// Requires the typed confirmation documented in ADR-0017.
#[tauri::command]
async fn delete_all_data(state: State<'_, Supervisor>, confirm: String) -> Result<Value, String> {
    state.delete_all_data(&confirm).await?;
    Ok(json!({ "ok": true }))
}

/// Build and run the Tauri application.
pub fn run() {
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).init();

    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .setup(|app| {
            let handle = app.handle().clone();
            let directory = data_dir(&handle);
            if let Err(error) = std::fs::create_dir_all(&directory) {
                log::error!("failed to create data dir {}: {error}", directory.display());
            }
            let supervisor = Supervisor::new(handle, directory);
            supervisor.clone().start();
            app.manage(supervisor);
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            worker_request,
            worker_shutdown,
            delete_all_data,
            open_original_file,
            open_external_url
        ])
        .build(tauri::generate_context!())
        .expect("error while building Lodestar")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                if let Some(supervisor) = app.try_state::<Supervisor>() {
                    supervisor.inner.stopping.store(true, Ordering::SeqCst);
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_the_startup_failure_the_worker_logged() {
        let line = r#"{"ts":"2026-11-30T00:00:00Z","level":"error","component":"worker","event":"worker.startup_failed","code":"storage.migration_required","message":"migration checksum mismatch: 0023_fit.sql","hint":"run scripts/repair_migration_checksums.py --apply"}"#;
        let failure = startup_failure_from_line(line).expect("the line is a failure");
        assert_eq!(failure["code"], "storage.migration_required");

        let envelope = startup_failure_envelope(Some("req-1"), &failure);
        assert_eq!(envelope["ok"], false);
        assert_eq!(envelope["id"], "req-1");
        assert_eq!(envelope["error"]["code"], "storage.migration_required");
        let message = envelope["error"]["message"].as_str().unwrap();
        assert!(message.contains("migration checksum mismatch"));
        assert!(message.contains("repair_migration_checksums.py"));
    }

    #[test]
    fn a_caller_without_a_reported_failure_gets_a_retryable_answer() {
        let envelope = unavailable_envelope_for(Some("req-2"), None);
        assert_eq!(envelope["ok"], false);
        assert_eq!(envelope["error"]["code"], "internal.unexpected");
        assert_eq!(envelope["error"]["message"], "worker is not available");
        // The worker is still starting, so another attempt can succeed; the
        // UI must not latch "Connection failed" on this answer.
        assert_eq!(envelope["error"]["retryable"], true);
    }

    #[test]
    fn a_reported_startup_failure_is_not_retryable() {
        let failure = json!({
            "code": "storage.migration_required",
            "message": "migration checksum mismatch",
            "hint": "run the repair script"
        });
        let envelope = unavailable_envelope_for(Some("req-3"), Some(&failure));
        assert_eq!(envelope["error"]["code"], "storage.migration_required");
        // Retrying cannot fix a start that already explained its cause.
        assert_eq!(envelope["error"]["retryable"], false);
    }

    #[test]
    fn ignores_ordinary_worker_log_lines() {
        assert!(startup_failure_from_line(r#"{"event":"crawl.failed"}"#).is_none());
        assert!(startup_failure_from_line("worker: starting").is_none());
    }

    #[test]
    fn finds_the_worker_sidecar_next_to_the_binary() {
        let root = std::env::temp_dir().join(format!(
            "lodestar-sidecar-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&root).unwrap();
        let sidecar = root.join("lodestar-worker-x86_64-test");
        std::fs::write(&sidecar, b"test").unwrap();

        assert_eq!(find_sidecar_in(&root), Some(sidecar));

        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn prefers_the_exact_bundled_worker_name_over_a_triple_suffixed_copy() {
        let root = std::env::temp_dir().join(format!(
            "lodestar-sidecar-exact-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&root).unwrap();
        let exact = root.join(SIDECAR_NAME);
        std::fs::write(&exact, b"exact").unwrap();
        std::fs::write(root.join("lodestar-worker-x86_64-test"), b"suffixed").unwrap();

        assert_eq!(find_sidecar_in(&root), Some(exact));

        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn delete_confirmation_must_be_the_exact_word() {
        assert!(valid_delete_confirmation("DELETE"));
        assert!(valid_delete_confirmation(" DELETE "));
        for value in ["delete", "Delete", "DELETE!", "yes", "", "DELET"] {
            assert!(!valid_delete_confirmation(value), "{value:?}");
        }
    }

    #[test]
    fn wiping_keeps_the_data_directory_and_removes_everything_inside() {
        let root = std::env::temp_dir().join(format!("lodestar-wipe-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(root.join("nested/deeper")).unwrap();
        std::fs::write(root.join("lodestar.sqlite"), b"db").unwrap();
        std::fs::write(root.join("nested/deeper/file.txt"), b"x").unwrap();

        wipe_data_dir(&root).unwrap();

        assert!(root.is_dir());
        assert_eq!(std::fs::read_dir(&root).unwrap().count(), 0);
        std::fs::remove_dir_all(root).ok();
    }

    #[test]
    fn external_urls_are_limited_to_http_and_https() {
        assert!(is_external_url("https://example.com/jobs/1"));
        assert!(is_external_url(" http://example.com "));
        assert!(!is_external_url("javascript:alert(1)"));
        assert!(!is_external_url("file:///etc/passwd"));
    }

    #[test]
    fn allowlist_matches_schema_registry() {
        assert!(is_allowed("system.hello"));
        assert!(is_allowed("diagnostics.sleep"));
        assert!(!is_allowed("system.unknown"));
    }

    /// The permanent invariant, not a milestone snapshot. Nothing that could
    /// submit, click or script a page may ever be forwarded (§13.5); which
    /// milestone's methods exist is the Python catalogue's business, and this
    /// allowlist already mirrors it because both are generated from
    /// `schemas/ipc/methods.json`.
    #[test]
    fn submission_capable_methods_are_never_allowed() {
        for method in [
            "browser.submit",
            "browser.click",
            "browser.press",
            "browser.evaluate",
            "browser.type",
        ] {
            assert!(
                !is_allowed(method),
                "{method} must never be forwarded: the user submits, not the app"
            );
        }
        for prefix in FORBIDDEN_PREFIXES {
            assert!(
                !ALLOWED_METHODS
                    .iter()
                    .any(|method| method.starts_with(prefix)),
                "allowlist must not contain {prefix}*, found a generated entry"
            );
        }
        // A declared method of this build is reachable; a typo is not.
        assert!(is_allowed("applications.create"));
        assert!(!is_allowed("applications.does_not_exist"));
    }

    #[test]
    fn backoff_is_exponential_and_capped() {
        assert_eq!(backoff_delay(1), Duration::from_secs(2));
        assert_eq!(backoff_delay(2), Duration::from_secs(4));
        assert_eq!(backoff_delay(3), Duration::from_secs(8));
        assert_eq!(backoff_delay(4), Duration::from_secs(16));
        assert_eq!(backoff_delay(5), Duration::from_secs(32));
        assert_eq!(backoff_delay(6), Duration::from_secs(60));
        assert_eq!(backoff_delay(99), Duration::from_secs(60));
    }

    #[test]
    fn protocol_version_is_one() {
        assert_eq!(PROTOCOL_VERSION, 1);
    }

    #[test]
    fn restart_budget_allows_five_then_stops() {
        let mut policy = default_restart_policy();
        let start = Instant::now();
        for attempt in 1..=5 {
            assert_eq!(policy.attempt(start), Some(attempt));
        }
        // The sixth crash inside the window is fatal: the supervisor gives up.
        assert_eq!(policy.attempt(start), None);
        assert_eq!(policy.attempt(start + Duration::from_secs(10)), None);
    }

    #[test]
    fn restart_window_slides() {
        let mut policy = RestartPolicy::new(2, Duration::from_secs(300));
        let start = Instant::now();
        assert_eq!(policy.attempt(start), Some(1));
        assert_eq!(policy.attempt(start + Duration::from_secs(60)), Some(2));
        // Third crash inside the window is refused.
        assert_eq!(policy.attempt(start + Duration::from_secs(120)), None);
        // Once the first attempt ages out, a new restart is allowed again.
        assert_eq!(policy.attempt(start + Duration::from_secs(301)), Some(2));
    }

    #[test]
    fn empty_and_unknown_methods_are_never_allowed() {
        for method in ["", " ", "SYSTEM.HELLO", "system.hello ", "system.hello\n"] {
            assert!(!is_allowed(method), "{method:?} must not be forwarded");
        }
        // The allowlist is generated from the schema registry; it must not
        // contain blanks or duplicates.
        assert!(!ALLOWED_METHODS.is_empty());
        let unique: std::collections::HashSet<&&str> = ALLOWED_METHODS.iter().collect();
        assert_eq!(unique.len(), ALLOWED_METHODS.len());
        assert!(ALLOWED_METHODS
            .iter()
            .all(|method| !method.trim().is_empty()));
    }

    #[test]
    fn open_validation_rejects_paths_outside_the_data_dir() {
        let base = std::env::temp_dir().join(format!("lodestar-open-{}", uuid::Uuid::new_v4()));
        let root = base.join("worker");
        let outside = base.join("outside.txt");
        std::fs::create_dir_all(root.join("resumes")).unwrap();
        std::fs::write(root.join("resumes").join("cv.txt"), b"x").unwrap();
        std::fs::write(&outside, b"x").unwrap();

        assert!(resolve_inside(&root, &root.join("resumes").join("cv.txt")).is_ok());
        assert!(resolve_inside(&root, &outside).is_err());
        assert!(resolve_inside(&root, &root.join("missing.txt")).is_err());

        std::fs::remove_dir_all(&base).ok();
    }

    #[test]
    fn repo_root_contains_the_python_package() {
        // The dev supervisor resolves the worker module from here; if this
        // breaks, `tauri dev` spawns a worker that cannot import `app`.
        let root = repo_root().expect("repository root should be discoverable");
        assert!(root.join("app").join("worker").join("main.py").is_file());
    }
}
