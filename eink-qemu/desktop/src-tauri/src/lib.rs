//! eink-qemu desktop: Tauri commands over the emulator session, the SD card
//! image and the app's settings. The WebView is the browser page's interface.
//!
//! Host files are reached only through paths the user chose: native dialogs
//! run here in Rust, and files dropped on the window are recorded from the
//! window's drop event. Commands that take a host path from the WebView
//! accept only those recorded paths.

mod settings;
mod bridge;

use eink_core::cards::{card_key, identity_key, open_card, reserve, reserve_path, validate_card, Card};
use eink_core::script::automation::{Automation, Finalizer};
use eink_core::script::events::RunEvents;
use eink_core::session::{self, AppError, Events, QemuPaths, Session, SessionInfo, StartOptions};
use eink_core::{display, firmware, heap, heapview, sd};
use serde::Serialize;
use settings::{Settings, SettingsPatch};
use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use tauri::ipc::{Channel, InvokeBody, InvokeResponseBody, Request, Response};
use tauri::{DragDropEvent, Emitter, Manager, RunEvent, State, WindowEvent};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_opener::OpenerExt;
use tokio::sync::oneshot;

const MAX_FIRMWARE: u64 = 64 * 1024 * 1024;
const MAX_SCREENSHOT: usize = 64 * 1024 * 1024;
const MAX_GRANTS: usize = 20_000;

/// The session's output, forwarded to the WebView: events, and the channels
/// of the WebView that attached last.
struct DesktopEvents {
    app: tauri::AppHandle,
    logs: Mutex<Option<Channel<Vec<String>>>>,
    frames: Mutex<Option<Channel<InvokeResponseBody>>>,
    /// A scripted run's recorder (`eink-qemu run --gui`), which sees everything too.
    run: Option<Arc<RunEvents>>,
}

impl Events for DesktopEvents {
    fn session(&self, info: &SessionInfo) {
        let _ = self.app.emit("session", info);
        if let Some(run) = &self.run {
            run.session(info);
        }
    }
    fn sd_reset(&self) {
        let _ = self.app.emit("sd-reset", ());
    }
    fn logs(&self, lines: Vec<String>) {
        if let Some(run) = &self.run {
            run.logs(lines.clone());
        }
        if let Some(channel) = self.logs.lock().unwrap().as_ref() {
            let _ = channel.send(lines);
        }
    }
    fn display(&self, message: &[u8]) {
        if let Some(run) = &self.run {
            run.display(message);
        }
        if let Some(frames) = self.frames.lock().unwrap().as_ref() {
            let _ = frames.send(InvokeResponseBody::Raw(message.to_vec()));
        }
    }
}

struct App {
    bridge: bridge::Control,
    session: Arc<Session>,
    events: Arc<DesktopEvents>,
    settings: Mutex<Settings>,
    settings_path: PathBuf,
    default_card: PathBuf,
    locks: PathBuf,
    /// Host paths the user chose in a dialog or dropped on the window.
    grants: Mutex<HashSet<PathBuf>>,
    /// Startup problems the WebView shows once it attaches.
    problems: Mutex<Vec<String>>,
    card_notices: Mutex<Vec<String>>,
    /// The heap view: ELF, symbols, allocation log, history.
    heap: tokio::sync::Mutex<heapview::HeapView>,
    /// A scripted run's finalizer (`eink-qemu run --gui`), run before the app quits.
    automation: Arc<Mutex<Option<Finalizer>>>,
}

impl App {
    /// Change the settings and save them; nothing changes when saving fails.
    fn update(&self, change: impl FnOnce(&mut Settings) -> Result<(), AppError>) -> Result<Settings, AppError> {
        let mut settings = self.settings.lock().unwrap();
        settings.update_and_save(&self.settings_path, change)
    }

    fn card_info(&self, path: &Path) -> Option<FileInfo> {
        let mut info = file_info(path)?;
        info.is_default = card_key(path) == card_key(&self.default_card);
        Some(info)
    }

    fn grant(&self, paths: impl IntoIterator<Item = PathBuf>) {
        let mut grants = self.grants.lock().unwrap();
        if grants.len() > MAX_GRANTS {
            grants.clear();
        }
        grants.extend(paths);
    }

    fn granted(&self, path: &Path) -> Result<(), AppError> {
        if self.grants.lock().unwrap().contains(path) {
            Ok(())
        } else {
            Err(AppError::new("EPERM", format!("{} was not chosen in a dialog or dropped on the window.", path.display())))
        }
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct FileInfo {
    path: String,
    name: String,
    size: u64,
    is_default: bool,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct Attached {
    session: SessionInfo,
    settings: Settings,
    card: Option<FileInfo>,
    firmware: Option<FileInfo>,
    /// The heap view's ELF.
    elf: Option<FileInfo>,
    platform: &'static str,
    /// EINK_QEMU_AUTOSTART: start the chosen firmware as soon as the WebView attaches.
    autostart: bool,
    /// EINK_QEMU_PANE: the output tab to open ("console" or "heap").
    pane: Option<String>,
    /// Startup problems to show: a saved card or firmware that is unusable.
    problems: Vec<String>,
    card_notices: Vec<String>,
}

fn file_info(path: &Path) -> Option<FileInfo> {
    let size = std::fs::metadata(path).ok()?.len();
    Some(FileInfo {
        path: path.to_string_lossy().into_owned(),
        name: path.file_name()?.to_string_lossy().into_owned(),
        size,
        is_default: false,
    })
}

/// The lock directory shared by every instance of this user, whatever data
/// directory each uses, so a card has one owner across instances.
fn locks_dir(app: &tauri::AppHandle) -> PathBuf {
    // The command-line tool's override (for a sandbox), so the two can still
    // share one directory when both are started with it.
    if let Some(dir) = std::env::var_os("EINK_QEMU_LOCKS").filter(|d| !d.is_empty()) {
        return PathBuf::from(dir);
    }
    app.path()
        .app_data_dir()
        .unwrap_or_else(|_| std::env::temp_dir().join("eink-qemu"))
        .join("locks")
}

fn check_firmware(path: &Path) -> Result<FileInfo, AppError> {
    let meta = std::fs::metadata(path).map_err(|_| AppError::new("ENOENT", format!("{} does not exist.", path.display())))?;
    let extension = path.extension().map(|e| e.to_string_lossy().to_lowercase());
    if !meta.is_file() || meta.len() > MAX_FIRMWARE {
        return Err(AppError::new("EINVAL", "Firmware must be a file of at most 64 MiB."));
    }
    // The EEGOREAD download endpoint can save the file as just "firmware".
    if extension.is_none() {
        use std::io::Read;
        let mut header = [0; 24];
        std::fs::File::open(path)?.read_exact(&mut header)
            .map_err(|_| AppError::new("EINVAL", "Expected an ESP firmware image."))?;
        if firmware::chip(path, &header).is_none() {
            return Err(AppError::new("EINVAL", "Expected an ESP firmware image."));
        }
    } else if !matches!(extension.as_deref(), Some("bin" | "xota")) {
        return Err(AppError::new("EINVAL", "Choose an ESP firmware image or an X4 Pro .xota update."));
    }
    file_info(path).ok_or_else(|| AppError::new("EINVAL", "Unreadable firmware path."))
}

/// CLI inputs can be build directories or files without a GUI-supported
/// extension. Keep their prepared image selected so Stop → Start can boot
/// again, with the build's bootloader and partition table intact.
fn automation_firmware(source: &Path, flash: &Path) -> Result<PathBuf, AppError> {
    let path = if source.extension().is_some() && check_firmware(source).is_ok() { source } else { flash };
    check_firmware(path)?;
    // Preserve a symlink's supported filename extension.
    std::path::absolute(path).map_err(Into::into)
}

/// Native dialogs, run from Rust so the WebView never names host paths.
enum Pick<'a> {
    Open { title: &'a str, filter: Option<(&'a str, &'a [&'a str])> },
    OpenMany { title: &'a str, folders: bool },
    Save { title: &'a str, name: &'a str, filter: Option<(&'a str, &'a [&'a str])> },
}

async fn pick(app: &tauri::AppHandle, pick: Pick<'_>) -> Vec<PathBuf> {
    let mut builder = app.dialog().file();
    if let Some(window) = app.get_webview_window("main") {
        builder = builder.set_parent(&window);
    }
    let (tx, rx) = oneshot::channel::<Vec<PathBuf>>();
    let one = |path: Option<tauri_plugin_dialog::FilePath>| path.and_then(|p| p.into_path().ok()).into_iter().collect::<Vec<_>>();
    match pick {
        Pick::Open { title, filter } => {
            builder = builder.set_title(title);
            if let Some((name, extensions)) = filter {
                builder = builder.add_filter(name, extensions);
            }
            builder.pick_file(move |path| {
                let _ = tx.send(one(path));
            });
        }
        Pick::OpenMany { title, folders } => {
            let selected = move |paths: Option<Vec<tauri_plugin_dialog::FilePath>>| {
                let paths = paths.unwrap_or_default().into_iter().filter_map(|p| p.into_path().ok()).collect();
                let _ = tx.send(paths);
            };
            if folders { builder.set_title(title).pick_folders(selected); }
            else { builder.set_title(title).pick_files(selected); }
        }
        Pick::Save { title, name, filter } => {
            builder = builder.set_title(title).set_file_name(name);
            if let Some((name, extensions)) = filter {
                builder = builder.add_filter(name, extensions);
            }
            builder.save_file(move |path| {
                let _ = tx.send(one(path));
            });
        }
    }
    rx.await.unwrap_or_default()
}

#[tauri::command]
fn attach(
    app: State<'_, App>,
    logs: Channel<Vec<String>>,
    frames: Channel<InvokeResponseBody>,
) -> Attached {
    *app.events.logs.lock().unwrap() = Some(logs);
    // The screen lock is held until the channel is swapped, so no update
    // falls between the snapshot and the new channel.
    app.session.with_screen(|screen| {
        if let Some(screen) = screen {
            let _ = frames.send(InvokeResponseBody::Raw(display::size_message(screen.width, screen.height)));
            let mut frame = Vec::with_capacity(24 + screen.pixels.len());
            for value in [display::MSG_FRAME, 1, 0, 0, screen.width, screen.height] {
                frame.extend_from_slice(&value.to_le_bytes());
            }
            frame.extend_from_slice(&screen.pixels);
            let _ = frames.send(InvokeResponseBody::Raw(frame));
        }
        *app.events.frames.lock().unwrap() = Some(frames);
    });
    let settings = app.settings.lock().unwrap().clone();
    let firmware = settings.firmware.as_deref().and_then(|path| check_firmware(path).ok());
    let elf = settings.elf.as_deref().and_then(file_info);
    Attached {
        elf,
        session: app.session.info(),
        firmware,
        card: app.session.card_path().as_deref().and_then(|p| app.card_info(p)),
        settings,
        platform: std::env::consts::OS,
        autostart: std::env::var_os("EINK_QEMU_AUTOSTART").is_some_and(|v| v == "1"),
        pane: std::env::var("EINK_QEMU_PANE").ok(),
        problems: std::mem::take(&mut *app.problems.lock().unwrap()),
        card_notices: std::mem::take(&mut *app.card_notices.lock().unwrap()),
    }
}

/// The WebView's own diagnostics, for the EINK_QEMU_LOG file.
#[tauri::command]
fn note(app: State<'_, App>, line: String) {
    app.session.note(&line);
}

#[tauri::command]
fn settings_set(app: State<'_, App>, patch: SettingsPatch) -> Result<Settings, AppError> {
    app.update(|settings| settings.apply(patch).map_err(|message| AppError::new("EINVAL", message)))
}

/// The firmware card: the chosen firmware, its device, the ELF, and what
/// was chosen before.
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct Setup {
    settings: Settings,
    firmware: Option<firmware::FirmwareInfo>,
    elf: Option<FileInfo>,
    /// Whether the ELF built the firmware; None when that cannot be told.
    elf_matches: Option<bool>,
    /// An ELF beside the firmware that was left out: another build's.
    elf_skipped: Option<String>,
    recent: Vec<RecentInfo>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct RecentInfo {
    path: String,
    name: String,
    parent: String,
    device: String,
    elf: bool,
}

async fn read_image(path: &Path) -> Result<Vec<u8>, AppError> {
    check_firmware(path)?;
    tokio::fs::read(path).await.map_err(|e| AppError::new("ENOENT", format!("Cannot read {}: {e}", path.display())))
}

/// The ELF beside `firmware` that built it, or that cannot be told apart;
/// and the name of one left out as another build's.
async fn find_elf(firmware: &Path, image: &[u8]) -> (Option<(PathBuf, Arc<heap::Elf>)>, Option<String>) {
    let mut skipped = None;
    for path in firmware::elf_candidates(firmware) {
        let Ok(elf) = heapview::read_elf(path.clone()).await else { continue };
        match elf.matches(image) {
            Some(false) => skipped = skipped.or_else(|| path.file_name().map(|n| n.to_string_lossy().into_owned())),
            _ => return (Some((path, Arc::new(elf))), None),
        }
    }
    (None, skipped)
}

/// The card's contents. With `detect`, an ELF beside the firmware is taken
/// up when none is chosen.
async fn setup(app: &App, detect: bool) -> Result<Setup, AppError> {
    let mut settings = app.settings.lock().unwrap().clone();
    let image = match settings.firmware.as_deref() {
        Some(path) => read_image(path).await.ok(),
        None => None,
    };
    let mut skipped = None;
    if let (true, None, Some(path), Some(image)) = (detect, &settings.elf, settings.firmware.clone(), image.as_deref()) {
        let (found, left) = find_elf(&path, image).await;
        skipped = left;
        if let Some((elf, read)) = found {
            settings = app.update(|settings| {
                settings.elf = Some(elf);
                settings.elf_auto = true;
                settings.remember();
                Ok(())
            })?;
            app.heap.lock().await.set_elf(Some(read));
        }
    }
    let elf_matches = match (settings.elf.as_deref(), image.as_deref()) {
        (Some(path), Some(image)) => app.heap.lock().await.elf(path).await.ok().and_then(|elf| elf.matches(image)),
        _ => None,
    };
    let recent = settings.recent.iter()
        .filter(|r| r.firmware.is_file())
        .map(|r| RecentInfo {
            path: r.firmware.to_string_lossy().into_owned(),
            name: r.firmware.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default(),
            parent: firmware::parent_name(&r.firmware),
            device: r.device.clone(),
            elf: r.elf.as_ref().is_some_and(|e| e.is_file()),
        })
        .collect();
    Ok(Setup {
        firmware: settings.firmware.as_deref().zip(image.as_deref()).map(|(path, image)| firmware::describe(path, image)),
        elf: settings.elf.as_deref().and_then(file_info),
        elf_matches,
        elf_skipped: skipped,
        recent,
        settings,
    })
}

/// Make `path` the firmware. Its device is the one it ran on before, else
/// its image record, size, filename, vendor profile or chip default. Its ELF is the one beside it that
/// built it, else the one chosen for it before.
async fn choose_firmware(app: &App, path: PathBuf) -> Result<Setup, AppError> {
    let image = read_image(&path).await?;
    let chip = firmware::chip(&path, &image);
    let record = eink_core::flash::image_record(&image);
    let (found, skipped) = find_elf(&path, &image).await;
    let found_path = found.as_ref().map(|(p, _)| p.clone());
    let settings = app.update(|settings| {
        let before = settings.recent.iter().find(|r| r.firmware == path).cloned();
        let remembered = before.as_ref().map(|r| r.device.as_str());
        if let Some(chip) = chip {
            let explicit = remembered.filter(|d| chip.devices().contains(d));
            settings.device = chip.image_device(&path, explicit.or(record.machine), &image).to_string();
        } else if let Some(device) = remembered.filter(|&d| d != "auto") {
            settings.device = device.to_string();
        }
        let same = settings.firmware.as_ref() == Some(&path);
        if let Some(elf) = found_path {
            settings.elf = Some(elf);
            settings.elf_auto = true;
        } else if let Some(chosen) = before.filter(|r| !r.elf_auto).and_then(|r| r.elf).filter(|e| e.is_file()) {
            settings.elf = Some(chosen);
            settings.elf_auto = false;
        } else if !same || settings.elf_auto {
            settings.elf = None;
            settings.elf_auto = false;
        }
        settings.firmware = Some(path.clone());
        settings.remember();
        Ok(())
    })?;
    {
        let mut heap = app.heap.lock().await;
        match (found, settings.elf.as_deref()) {
            (Some((_, read)), _) => heap.set_elf(Some(read)),
            (None, Some(elf)) => { let _ = heap.elf(elf).await; }
            (None, None) => heap.set_elf(None),
        }
    }
    let mut setup = setup(app, false).await?;
    setup.elf_skipped = skipped;
    Ok(setup)
}

/// The firmware card's contents. With `detect`, an ELF built beside the
/// firmware is taken up when none is chosen.
#[tauri::command]
async fn firmware_setup(app: State<'_, App>, detect: bool) -> Result<Setup, AppError> {
    setup(&app, detect).await
}

/// Choose the firmware in a native dialog. None when cancelled.
#[tauri::command]
async fn firmware_pick(handle: tauri::AppHandle, app: State<'_, App>) -> Result<Option<Setup>, AppError> {
    let Some(path) = pick(&handle, Pick::Open { title: "Choose firmware", filter: None })
        .await
        .into_iter()
        .next()
    else {
        return Ok(None);
    };
    choose_firmware(&app, path).await.map(Some)
}

/// Use a firmware file that was dropped on the window.
#[tauri::command]
async fn firmware_use(app: State<'_, App>, path: PathBuf) -> Result<Setup, AppError> {
    app.granted(&path)?;
    choose_firmware(&app, path).await
}

/// Choose a firmware from the recent list again.
#[tauri::command]
async fn firmware_recent(app: State<'_, App>, path: PathBuf) -> Result<Setup, AppError> {
    if !app.settings.lock().unwrap().recent.iter().any(|r| r.firmware == path) {
        return Err(AppError::new("EPERM", format!("{} is not a recent firmware.", path.display())));
    }
    choose_firmware(&app, path).await
}

#[tauri::command]
async fn firmware_read(app: State<'_, App>) -> Result<Response, AppError> {
    let path = app.settings.lock().unwrap().firmware.clone()
        .ok_or_else(|| AppError::new("ENOENT", "Choose a firmware .bin, an X4 Pro .xota update, or a 16 or 32 MiB flash dump."))?;
    check_firmware(&path)?;
    let bytes = tokio::fs::read(&path).await
        .map_err(|e| AppError::new("ENOENT", format!("Cannot read {}: {e}", path.display())))?;
    if bytes.len() as u64 > MAX_FIRMWARE {
        return Err(AppError::new("EINVAL", "Firmware must be a file of at most 64 MiB."));
    }
    Ok(Response::new(bytes))
}

fn validate_start(options: &mut StartOptions, length: usize) -> Result<(), AppError> {
    if options.machine == "auto" || !settings::DEVICES.contains(&options.machine.as_str()) {
        return Err(AppError::new("EINVAL", format!("Unknown device: {}.", options.machine)));
    }
    let capacity = eink_core::flash::flash_size(&options.machine);
    if length != capacity {
        return Err(AppError::new("EINVAL", format!("The composed flash image must be {} MiB.", capacity >> 20)));
    }
    if !settings::PANELS.contains(&options.panel.as_str()) {
        return Err(AppError::new("EINVAL", format!("Unknown panel: {}.", options.panel)));
    }
    let ssd = matches!(options.panel.as_str(), "ssd1677" | "ssd2677");
    match options.machine.as_str() {
        "x4" => options.panel = "ssd1677".into(),
        "sticky" if !ssd => options.panel = "ssd1677".into(),
        "x4c" if options.panel == "ssd2677" => options.panel = "uc8279-68".into(),
        "x4pro" if ssd => options.panel = "uc8279-68".into(),
        _ => {}
    }
    Ok(())
}

/// Body: the composed flash image. Header `x-options`: StartOptions JSON.
#[tauri::command]
async fn start(window: tauri::WebviewWindow, app: State<'_, App>, request: Request<'_>) -> Result<SessionInfo, AppError> {
    bridge::check_window(window.label()).map_err(|error| AppError::new(&error.code, error.message))?;
    let InvokeBody::Raw(flash) = request.body() else {
        return Err(AppError::new("EINVAL", "Expected the flash image as the request body."));
    };
    let mut options: StartOptions = request
        .headers()
        .get("x-options")
        .and_then(|value| value.to_str().ok())
        .and_then(|text| serde_json::from_str(text).ok())
        .ok_or_else(|| AppError::new("EINVAL", "Missing start options."))?;
    validate_start(&mut options, flash.len())?;
    options.wifi = session::image_wifi(flash, options.wifi, false).map_err(|e| AppError::new("EINVAL", e))?;
    let flash = flash.clone();
    let _bridge_gate = app.bridge.gate.lock().await;
    if app.session.info().state != "idle" { return Err(AppError::busy()); }
    let network = bridge::launch_lease(&app, options.wifi, options.wifi_mode).await
        .map_err(|error| AppError::new("EBRIDGE", error.message))?;
    let trace = trace_plan(&app, &flash).await;
    if let Some((target, lease)) = network {
        app.session.start_with_network_lease(options, flash, trace, target, lease).await
    } else { app.session.start(options, flash, trace).await }
}

#[tauri::command]
async fn stop(app: State<'_, App>) -> Result<(), AppError> {
    app.session.stop().await
}

#[tauri::command]
async fn reset(app: State<'_, App>) -> Result<(), AppError> {
    app.session.reset().await
}

// Synchronous: commands run in arrival order, so a release follows its press.
#[tauri::command]
fn key(app: State<'_, App>, key: String, down: bool) {
    app.session.key(key, down);
}

#[tauri::command]
fn touch(app: State<'_, App>, x: f64, y: f64, down: bool) {
    app.session.touch(x, y, down);
}

async fn use_card(app: &App, card: Card) -> Result<FileInfo, AppError> {
    let path = card.path.clone();
    let info = app.card_info(&path).ok_or_else(|| AppError::new("EIO", "Cannot read the SD image."))?;
    app.session
        .select_card(card, |path| {
            app.update(|settings| {
                settings.remember_card(path.to_path_buf());
                Ok(())
            })
            .map(|_| ())
        })
        .await?;
    Ok(info)
}

/// Open another SD image (native dialog). None when cancelled.
#[tauri::command]
async fn card_pick_open(handle: tauri::AppHandle, app: State<'_, App>) -> Result<Option<FileInfo>, AppError> {
    let Some(path) = pick(&handle, Pick::Open { title: "Open SD image", filter: Some(("SD image", &["img", "bin"])) })
        .await
        .into_iter()
        .next()
    else {
        return Ok(None);
    };
    if app.session.reopen_card(&app.locks, &path).await? {
        return app.card_info(&path).map(Some).ok_or_else(|| AppError::new("EIO", "Cannot read the SD image."));
    }
    let card = open_card(&app.locks, &path)?;
    use_card(&app, card).await.map(Some)
}

#[tauri::command]
fn card_recent(app: State<'_, App>) -> Vec<FileInfo> {
    let current = app.session.card_path();
    let settings = app.settings.lock().unwrap();
    let mut cards = vec![FileInfo {
        path: app.default_card.to_string_lossy().into_owned(), name: "Default card".into(),
        size: std::fs::metadata(&app.default_card).map(|m| m.len()).unwrap_or(0), is_default: true,
    }];
    cards.extend(settings.recent_cards.iter()
        .filter(|path| current.as_ref().is_none_or(|p| card_key(p) != card_key(path))
            && card_key(path) != card_key(&app.default_card))
        .filter_map(|path| app.card_info(path)));
    cards
}

#[tauri::command]
async fn card_use_recent(app: State<'_, App>, path: PathBuf) -> Result<FileInfo, AppError> {
    let default = card_key(&path) == card_key(&app.default_card);
    if !default && !app.settings.lock().unwrap().recent_cards.contains(&path) {
        return Err(AppError::new("EPERM", "That SD card is not in the recent cards."));
    }
    if app.session.reopen_card(&app.locks, &path).await? {
        return app.card_info(&path).ok_or_else(|| AppError::new("ENOENT", "No SD card is open."));
    }
    let card = if default {
        let mut settings = Settings::default();
        let mut problems = Vec::new();
        startup_card(&mut settings, app.default_card.parent().unwrap(), &app.locks, &mut problems, &mut Vec::new())
            .ok_or_else(|| AppError::new("EIO", problems.join(" ")))?
    } else { open_card(&app.locks, &path)? };
    use_card(&app, card).await
}

#[tauri::command]
async fn card_erase(app: State<'_, App>) -> Result<(), AppError> {
    app.session.with_card(true, sd::erase).await
}

/// A card just made or resized: the file, and its size, cluster size and
/// whether it is sparse (else it is the 128 MiB fallback).
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct MadeCard {
    card: Option<FileInfo>,
    made: sd::MadeCard,
}

/// Make a new blank FAT32 card of `size` bytes (native save dialog), which
/// becomes the card in use. The destination is locked before it is replaced.
#[tauri::command]
async fn card_pick_new(handle: tauri::AppHandle, app: State<'_, App>, size: u64) -> Result<Option<MadeCard>, AppError> {
    sd::check_size(size)?;
    if app.session.info().state != "idle" {
        return Err(AppError::new("EBUSY", "Stop the emulator before changing the SD card."));
    }
    let Some(path) = pick(&handle, Pick::Save { title: "New blank SD card", name: "sd.img", filter: Some(("SD image", &["img"])) })
        .await
        .into_iter()
        .next()
    else {
        return Ok(None);
    };
    let locks = app.locks.clone();
    // The card in use is replaced in place under its own reservation; any
    // other destination is reserved before anything is written.
    let made = app
        .session
        .while_idle(|current| {
            // Only the very same path is replaced in place; a hard link to
            // the card in use is another name, which becomes its own card.
            let ours = current.is_some_and(|card| card_key(&card.path) == card_key(&path));
            if let Some(card) = current.filter(|_| ours) {
                // Replace the card itself, not a symbolic link that names it.
                let made = sd::create_card(&card.path, size)?;
                // The blank card is a new file: its identity replaces the old one.
                card.lock.lock().unwrap().refresh(&locks, &card.path)?;
                Ok((None, made))
            } else {
                let alias = current.is_some_and(|card| identity_key(&card.path).is_some() && identity_key(&card.path) == identity_key(&path));
                let mut reservation = if alias { reserve_path(&locks, &path)? } else { reserve(&locks, &path)? };
                let made = sd::create_card(&path, size)?;
                reservation.refresh(&locks, &path)?;
                Ok((Some(reservation), made))
            }
        })
        .await?;
    let card = match made.0 {
        Some(lock) => Some(use_card(&app, Card { path: validate_card(&path)?, lock: lock.into() }).await?),
        None => app.card_info(&path),
    };
    Ok(Some(MadeCard { card, made: made.1 }))
}

/// Make the card in use `size` bytes: its files are copied into a new card
/// with 32 KiB clusters, which takes its place (sd::resize).
#[tauri::command]
async fn card_resize(app: State<'_, App>, size: u64) -> Result<MadeCard, AppError> {
    sd::check_size(size)?;
    let locks = app.locks.clone();
    let made = app
        .session
        .while_idle(|current| {
            let card = current.ok_or_else(|| AppError::new("ENOENT", "No SD card is open."))?;
            // Copying a full card takes a while: let other tasks run meanwhile.
            let made = tokio::task::block_in_place(|| sd::resize(&card.path, size))?;
            card.lock.lock().unwrap().refresh(&locks, &card.path)?;
            Ok(made)
        })
        .await?;
    Ok(MadeCard { card: app.session.card_path().as_deref().and_then(|p| app.card_info(p)), made })
}

/// Save a copy of the card (native save dialog; the guest is paused while
/// it is copied). Returns where it went, or None when cancelled.
#[tauri::command]
async fn card_pick_copy(handle: tauri::AppHandle, app: State<'_, App>) -> Result<Option<String>, AppError> {
    let name = app.session.card_path().and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()))
        .unwrap_or_else(|| "sd.img".into());
    let Some(dest) = pick(&handle, Pick::Save { title: "Save a copy of the SD card", name: &name, filter: Some(("SD image", &["img"])) })
        .await
        .into_iter()
        .next()
    else {
        return Ok(None);
    };
    // Held until the copy is written, so no instance opens it meanwhile.
    let _reservation = reserve(&app.locks, &dest)?;
    let target = dest.clone();
    app.session
        .with_card(false, move |card| {
            let same_file = identity_key(&target).is_some() && identity_key(&target) == identity_key(card);
            if card_key(&target) == card_key(card) || same_file {
                return Err(sd::SdError::new("EINVAL", "Choose a different file for the copy."));
            }
            // Through a temporary file beside the destination, then renamed,
            // so a failure never leaves half a card there.
            let dir = target.parent().filter(|p| !p.as_os_str().is_empty()).unwrap_or(Path::new("."));
            let temp = tempfile::Builder::new().prefix(".eink-qemu-copy-").tempfile_in(dir).map_err(|e| sd::SdError::new("EIO", e.to_string()))?;
            // Sparse like the card, so a 16 GiB card copies as what it holds.
            sd::sparse_copy(card, temp.as_file()).map_err(|e| sd::SdError::new("EIO", e.to_string()))?;
            temp.persist(&target).map(|_| ()).map_err(|e| sd::SdError::new("EIO", e.error.to_string()))
        })
        .await?;
    Ok(Some(dest.to_string_lossy().into_owned()))
}

#[tauri::command]
async fn sd_list(app: State<'_, App>, path: String) -> Result<sd::SdListing, AppError> {
    app.session.with_card(false, move |card| sd::list(card, &path)).await
}

/// Choose host files to copy onto the card (native dialog). They become
/// valid sources for sd_plan_upload and sd_upload.
#[tauri::command]
async fn sd_pick_sources(handle: tauri::AppHandle, app: State<'_, App>, folders: bool) -> Result<Vec<String>, AppError> {
    let paths = pick(&handle, Pick::OpenMany { title: "Copy to the SD card", folders }).await;
    app.grant(paths.iter().cloned());
    Ok(paths.iter().map(|p| p.to_string_lossy().into_owned()).collect())
}

fn granted_sources(app: &App, sources: &[PathBuf]) -> Result<(), AppError> {
    sources.iter().try_for_each(|source| app.granted(source))
}

#[tauri::command]
async fn sd_plan_upload(app: State<'_, App>, dir: String, sources: Vec<PathBuf>) -> Result<sd::UploadPlan, AppError> {
    granted_sources(&app, &sources)?;
    app.session.with_card(false, move |card| sd::plan_upload(card, &dir, &sources)).await
}

#[tauri::command]
/// `confirmed`: the plan's conflicts the user agreed to replace; the upload
/// is refused if the card changed since.
async fn sd_upload(app: State<'_, App>, dir: String, sources: Vec<PathBuf>, confirmed: Vec<String>) -> Result<sd::UploadPlan, AppError> {
    granted_sources(&app, &sources)?;
    app.session.with_card(true, move |card| sd::upload(card, &dir, &sources, &confirmed)).await
}

/// Save a file from the card to the computer (native save dialog).
#[tauri::command]
async fn sd_pick_export(handle: tauri::AppHandle, app: State<'_, App>, path: String) -> Result<Option<String>, AppError> {
    let name = path.rsplit('/').next().unwrap_or("file").to_string();
    let Some(dest) = pick(&handle, Pick::Save { title: "Save from the SD card", name: &name, filter: None })
        .await
        .into_iter()
        .next()
    else {
        return Ok(None);
    };
    let _reservation = reserve(&app.locks, &dest)?;
    let target = dest.clone();
    app.session.with_card(false, move |card| sd::export(card, &path, &target)).await?;
    Ok(Some(dest.to_string_lossy().into_owned()))
}

#[tauri::command]
async fn sd_mkdir(app: State<'_, App>, path: String) -> Result<(), AppError> {
    app.session.with_card(true, move |card| sd::mkdir(card, &path)).await
}

#[tauri::command]
async fn sd_rename(app: State<'_, App>, path: String, name: String) -> Result<(), AppError> {
    app.session.with_card(true, move |card| sd::rename(card, &path, &name)).await
}

#[tauri::command]
async fn sd_remove(app: State<'_, App>, path: String) -> Result<(), AppError> {
    app.session.with_card(true, move |card| sd::remove(card, &path)).await
}

/// Body: PNG bytes. Header `x-name`: the suggested file name. Opens a native
/// save dialog; returns where it was saved, or None when cancelled.
#[tauri::command]
async fn screenshot_save(handle: tauri::AppHandle, app: State<'_, App>, request: Request<'_>) -> Result<Option<String>, AppError> {
    let InvokeBody::Raw(bytes) = request.body() else {
        return Err(AppError::new("EINVAL", "Expected PNG bytes."));
    };
    if !bytes.starts_with(b"\x89PNG\r\n\x1a\n") || bytes.len() > MAX_SCREENSHOT {
        return Err(AppError::new("EINVAL", "Expected PNG bytes."));
    }
    let name = request
        .headers()
        .get("x-name")
        .and_then(|value| value.to_str().ok())
        .filter(|name| name.len() < 64 && name.chars().all(|c| c.is_ascii_alphanumeric() || "-_.".contains(c)))
        .unwrap_or("screen.png")
        .to_string();
    let bytes = bytes.clone();
    let Some(dest) = pick(&handle, Pick::Save { title: "Save screenshot", name: &name, filter: Some(("PNG image", &["png"])) })
        .await
        .into_iter()
        .next()
    else {
        return Ok(None);
    };
    let _reservation = reserve(&app.locks, &dest)?;
    tokio::fs::write(&dest, bytes).await?;
    Ok(Some(dest.to_string_lossy().into_owned()))
}

/// Show the open SD card image in Finder, Explorer or the file manager.
#[tauri::command]
fn card_reveal(handle: tauri::AppHandle, app: State<'_, App>) -> Result<(), AppError> {
    let path = app.session.card_path().ok_or_else(|| AppError::new("ENOENT", "No SD card is open."))?;
    handle.opener().reveal_item_in_dir(&path)
        .map_err(|e| AppError::new("EIO", format!("Could not show {}: {e}", path.display())))
}

/// Make `path` the heap view's ELF once it reads as one.
async fn use_elf(app: &App, path: PathBuf) -> Result<FileInfo, AppError> {
    let elf = heapview::read_elf(path.clone()).await?;
    let info = file_info(&path).ok_or_else(|| AppError::new("EINVAL", "Unreadable ELF path."))?;
    app.update(|settings| {
        settings.elf = Some(path);
        settings.elf_auto = false;
        settings.remember();
        Ok(())
    })?;
    app.heap.lock().await.set_elf(Some(Arc::new(elf)));
    Ok(info)
}

/// Choose the firmware's ELF in a native dialog. None when cancelled.
#[tauri::command]
async fn heap_pick_elf(handle: tauri::AppHandle, app: State<'_, App>) -> Result<Option<FileInfo>, AppError> {
    let Some(path) = pick(&handle, Pick::Open { title: "Choose the firmware's ELF", filter: Some(("ELF", &["elf"])) })
        .await
        .into_iter()
        .next()
    else {
        return Ok(None);
    };
    use_elf(&app, path).await.map(Some)
}

/// Use an ELF that was dropped on the window.
#[tauri::command]
async fn heap_use_elf(app: State<'_, App>, path: PathBuf) -> Result<FileInfo, AppError> {
    app.granted(&path)?;
    use_elf(&app, path).await
}

#[tauri::command]
async fn heap_forget_elf(app: State<'_, App>) -> Result<(), AppError> {
    app.update(|settings| {
        settings.elf = None;
        settings.elf_auto = false;
        settings.remember();
        Ok(())
    })?;
    app.heap.lock().await.set_elf(None);
    Ok(())
}

/// The running firmware's heaps, as heapview.py's /snapshot. The ELF is
/// read again when it was rebuilt; without one the heaps are still read.
#[tauri::command]
async fn heap_snapshot(app: State<'_, App>) -> Result<serde_json::Value, AppError> {
    let path = app.settings.lock().unwrap().elf.clone();
    app.heap.lock().await.snapshot(&app.session, path.as_deref()).await
}

/// The kept snapshot nearest `time` (seconds) and the one before it.
#[tauri::command]
async fn heap_snapshot_at(app: State<'_, App>, time: f64) -> Result<serde_json::Value, AppError> {
    Ok(app.heap.lock().await.snapshot_at(&app.session, time))
}

/// The current run's free-memory history, as heapview.py's /history.
#[tauri::command]
async fn heap_history(app: State<'_, App>) -> Result<serde_json::Value, AppError> {
    Ok(app.heap.lock().await.history(&app.session))
}

/// Allocation events, as heapview.py's /events.
#[tauri::command]
async fn heap_events(app: State<'_, App>, gen: u64, start: usize, stacks: usize, sites: usize) -> Result<serde_json::Value, AppError> {
    Ok(app.heap.lock().await.events(gen, start, stacks, sites))
}

/// Allocation site names from `from` on, for the Heap tab's map.
#[tauri::command]
async fn heap_sites(app: State<'_, App>, from: usize) -> Result<serde_json::Value, AppError> {
    Ok(app.heap.lock().await.sites(from))
}

/// A recorded allocation stack, symbolized, as heapview.py's /stack.
#[tauri::command]
async fn heap_stack(app: State<'_, App>, id: usize) -> Result<serde_json::Value, AppError> {
    Ok(app.heap.lock().await.stack(id))
}

/// Open the heap window (heap.html), or bring it forward.
#[tauri::command]
async fn heap_window(handle: tauri::AppHandle) -> Result<(), AppError> {
    if let Some(window) = handle.get_webview_window("heap") {
        let _ = window.unminimize();
        let _ = window.set_focus();
        return Ok(());
    }
    tauri::WebviewWindowBuilder::new(&handle, "heap", tauri::WebviewUrl::App("heap.html".into()))
        .title("Heap view")
        .inner_size(1280.0, 860.0)
        .min_inner_size(960.0, 600.0)
        .build()
        .map_err(|e| AppError::new("EIO", format!("Could not open the heap window: {e}")))?;
    Ok(())
}

/// Whether the run about to start records allocations: it needs the ELF,
/// the plugin, and the ELF to be the chosen firmware's.
async fn trace_plan(app: &App, flash: &[u8]) -> session::TracePlan {
    let Some(path) = app.settings.lock().unwrap().elf.clone() else {
        return Err("Restart the emulator to record where blocks were allocated.".into());
    };
    let Some(plugin) = app.session.qemu().heaptrace() else {
        return Err("This QEMU has no heaptrace plugin, so allocation stacks are not recorded.".into());
    };
    let elf = app.heap.lock().await.elf(&path).await.map_err(|e| format!("Allocation stacks are off: {}", e.message))?;
    match elf.trace_problem(flash) {
        Some(problem) => Err(format!("Allocation stacks are off: {problem}.")),
        None => Ok((plugin, path)),
    }
}

fn qemu_paths(app: &tauri::AppHandle) -> QemuPaths {
    // A build directory keeps its plugins in contrib/plugins; a package in qemu/plugins.
    let env_plugins = || std::env::var_os("EINK_QEMU_PLUGINS").map(PathBuf::from);
    if let Some(bin) = std::env::var_os("EINK_QEMU_BIN").map(PathBuf::from) {
        let plugins = env_plugins().unwrap_or_else(|| bin.join("contrib").join("plugins"));
        return QemuPaths { bin, share: std::env::var_os("EINK_QEMU_SHARE").map(Into::into), plugins };
    }
    if let Ok(resources) = app.path().resource_dir() {
        let qemu = resources.join("qemu");
        if qemu.join("bin").is_dir() {
            return QemuPaths { bin: qemu.join("bin"), share: Some(qemu.join("share")), plugins: env_plugins().unwrap_or(qemu.join("plugins")) };
        }
    }
    // Development: the repository's build directory.
    let build = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../build");
    QemuPaths { plugins: env_plugins().unwrap_or_else(|| build.join("contrib").join("plugins")), bin: build, share: None }
}

/// Open the saved card, or the default when none was chosen or it is missing. Problems
/// are reported, never fatal: the app opens without a card instead.
fn startup_card(settings: &mut Settings, data: &Path, locks: &Path, problems: &mut Vec<String>, notices: &mut Vec<String>) -> Option<Card> {
    let default = data.join("sd.img");
    let missing = settings.card.clone().filter(|path| {
        card_key(path) != card_key(&default)
            && std::fs::metadata(path).is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound)
    });
    let saved = settings.card.clone().filter(|path| {
        missing.is_none() && !(card_key(path) == card_key(&default)
            && std::fs::metadata(path).is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound))
    });
    if let Some(saved) = saved {
        return match open_card(locks, &saved) {
            Ok(card) => { settings.remember_card(card.path.clone()); Some(card) }
            Err(error) => {
                problems.push(format!(
                    "The SD card {} cannot be used: {} Open another card or make a new one from the card menu.",
                    saved.display(), error.message
                ));
                None
            }
        };
    }
    // Reserve the default card before looking at it, so two first launches
    // cannot both create it.
    let opened = reserve(locks, &default).and_then(|mut reservation| {
        if !default.try_exists()? {
            let made = sd::create_card(&default, sd::DEFAULT_CARD).map_err(|error| {
                AppError::new("EIO", format!("Could not create the default SD card {}: {}", default.display(), error.message))
            })?;
            if !made.sparse {
                notices.push(format!(
                    "{} cannot hold sparse files, so the new SD card is 128 MiB with 1 KiB clusters, not a 16 GiB card \
                     with the stock card's 32 KiB clusters. Make another from the card menu on a disk that can.",
                    data.display()
                ));
            }
            reservation.refresh(locks, &default)?;
        }
        Ok(Card { path: validate_card(&default)?, lock: reservation.into() })
    });
    match opened {
        Ok(card) => {
            settings.remember_card(card.path.clone());
            if let Some(missing) = missing {
                notices.push(format!("The SD card {} no longer exists. Using the default card {}.", missing.display(), card.path.display()));
            }
            Some(card)
        }
        Err(error) => {
            problems.push(format!(
                "The SD card {} cannot be used: {} Open another card or make a new one from the card menu.",
                default.display(),
                error.message
            ));
            None
        }
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .setup(|app| {
            // At Windows' larger display scales the default logical size can
            // extend below the taskbar, hiding the device controls. Let the
            // window manager fit it to the work area in that case.
            #[cfg(windows)]
            if let Some(window) = app.get_webview_window("main") {
                if let (Ok(Some(monitor)), Ok(size)) = (window.current_monitor(), window.outer_size()) {
                    let area = monitor.work_area();
                    if size.width > area.size.width || size.height > area.size.height {
                        window.maximize()?;
                    }
                }
            }
            // EINK_QEMU_DATA_DIR isolates an instance (settings, default card),
            // e.g. for tests running beside a normal window. Card locks stay
            // shared so two instances never edit one card.
            let (config, data) = match std::env::var_os("EINK_QEMU_DATA_DIR") {
                Some(dir) => (PathBuf::from(&dir), PathBuf::from(dir)),
                None => (app.path().app_config_dir()?, app.path().app_data_dir()?),
            };
            std::fs::create_dir_all(&data)?;
            let settings_path = config.join("settings.json");
            let mut problems = Vec::new();
            let mut card_notices = Vec::new();
            let mut settings = Settings::load(&settings_path, &mut problems);
            let locks = locks_dir(app.handle());
            // EINK_QEMU_AUTOMATION: a scripted run from `eink-qemu run --gui`
            // (with EINK_QEMU_DATA_DIR in its run directory): its card, its
            // firmware, and its steps once the session is up.
            let automation = match std::env::var_os("EINK_QEMU_AUTOMATION") {
                Some(path) => Some(Automation::load(Path::new(&path)).map_err(|e| format!("EINK_QEMU_AUTOMATION: {e}"))?),
                None => None,
            };
            let run_events = match &automation {
                Some(spec) => Some(Arc::new(RunEvents::new(&spec.dir, false)?)),
                None => None,
            };
            let card = match &automation {
                Some(spec) => {
                    settings.firmware = Some(automation_firmware(&spec.firmware, &spec.flash).map_err(|e| e.message)?);
                    settings.device = spec.machine.clone();
                    settings.elf = spec.elf.clone();
                    settings.turbo = spec.options.turbo;
                    settings.ghosting = spec.options.ghosting;
                    settings.wifi = spec.options.wifi;
                    settings.wifi_mode = spec.options.wifi_mode.as_str().into();
                    match spec.machine.as_str() {
                        "sticky" => settings.sticky_panel = spec.options.panel.clone(),
                        "x4c" => settings.x4c_panel = spec.options.panel.clone(),
                        "x4pro" => settings.panel = spec.options.panel.clone(),
                        _ => {}
                    }
                    settings.card = Some(spec.card.clone());
                    Some(open_card(&locks, &spec.card).map_err(|e| e.message)?)
                }
                None => startup_card(&mut settings, &data, &locks, &mut problems, &mut card_notices),
            };
            if let Some(firmware) = settings.firmware.as_deref() {
                if let Err(error) = check_firmware(firmware) {
                    problems.push(format!("The firmware {} cannot be used: {}", firmware.display(), error.message));
                }
            }
            let events = Arc::new(DesktopEvents { app: app.handle().clone(), logs: Mutex::default(), frames: Mutex::default(), run: run_events.clone() });
            let paths = qemu_paths(app.handle());
            // The session's tasks run on Tauri's Tokio runtime.
            let session = tauri::async_runtime::block_on({
                let events = events.clone();
                async move { Session::new(events, paths, card) }
            });
            let finalizer: Arc<Mutex<Option<Finalizer>>> = Arc::default();
            if let (Some(spec), Some(run_events)) = (automation, run_events) {
                let session = session.clone();
                let finalizer = finalizer.clone();
                tauri::async_runtime::spawn(async move {
                    eink_core::script::automation::run(session, run_events, spec, finalizer).await;
                });
            }
            let _ = settings.save(&settings_path);
            app.manage(App {
                bridge: Default::default(),
                session,
                events,
                settings: Mutex::new(settings),
                settings_path,
                default_card: data.join("sd.img"),
                locks,
                grants: Mutex::default(),
                problems: Mutex::new(problems),
                card_notices: Mutex::new(card_notices),
                heap: Default::default(),
                automation: finalizer,
            });
            // SIGTERM and SIGINT quit like the menu does, so QEMU stops and
            // the run directory is removed.
            #[cfg(unix)]
            {
                let handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    use tokio::signal::unix::{signal, SignalKind};
                    let (Ok(mut term), Ok(mut int)) = (signal(SignalKind::terminate()), signal(SignalKind::interrupt())) else {
                        return;
                    };
                    tokio::select! {
                        _ = term.recv() => {}
                        _ = int.recv() => {}
                    }
                    handle.exit(0);
                });
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            // The heap window belongs to the main one.
            if window.label() == "main" && matches!(event, WindowEvent::Destroyed) {
                if let Some(heap) = window.app_handle().get_webview_window("heap") {
                    let _ = heap.close();
                }
            }
            // Dropped files become valid sources for the commands that take paths.
            if let WindowEvent::DragDrop(DragDropEvent::Drop { paths, .. }) = event {
                if let Some(app) = window.app_handle().try_state::<App>() {
                    app.grant(paths.iter().cloned());
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            bridge::bridge_inspect,
            bridge::bridge_install,
            bridge::bridge_uninstall_support,
            bridge::bridge_plan,
            bridge::bridge_apply,
            bridge::bridge_keep,
            bridge::bridge_cancel,
            bridge::bridge_operation,
            bridge::bridge_verify,
            attach,
            note,
            settings_set,
            firmware_pick,
            firmware_use,
            firmware_recent,
            firmware_setup,
            firmware_read,
            start,
            stop,
            reset,
            key,
            touch,
            card_pick_open,
            card_recent,
            card_use_recent,
            card_erase,
            card_pick_new,
            card_pick_copy,
            card_resize,
            card_reveal,
            sd_list,
            sd_pick_sources,
            sd_plan_upload,
            sd_upload,
            sd_pick_export,
            sd_mkdir,
            sd_rename,
            sd_remove,
            screenshot_save,
            heap_pick_elf,
            heap_use_elf,
            heap_forget_elf,
            heap_snapshot,
            heap_snapshot_at,
            heap_history,
            heap_events,
            heap_stack,
            heap_sites,
            heap_window,
        ])
        .build(tauri::generate_context!())
        .expect("error while building eink-qemu");
    app.run(|handle, event| {
        if let RunEvent::Exit = event {
            if let Some(app) = handle.try_state::<App>() {
                if let Some(finalizer) = app.automation.lock().unwrap().as_ref() {
                    finalizer.finalize();
                }
                let session = app.session.clone();
                tauri::async_runtime::block_on(session.shutdown());
            }
        }
    });
}

#[cfg(test)]
mod automation_tests {
    use super::*;
    use eink_core::flash;

    fn test_app(payload: u8) -> Vec<u8> {
        // One 16-byte ESP32-C3 segment, followed by its checksum.
        let mut image = vec![0u8; 64];
        image[0] = 0xe9;
        image[1] = 1;
        image[12] = 5;
        image[24..28].copy_from_slice(&0x3fc8_0000u32.to_le_bytes());
        image[28..32].copy_from_slice(&16u32.to_le_bytes());
        image[32..48].fill(payload);
        image[63] = 0xef;
        flash::validate_app(&image).unwrap();
        image
    }

    #[test]
    fn start_checks_board_capacity_and_panel() {
        for (machine, mib, panel, expected) in [
            ("sticky", 32, "uc8179", "ssd1677"), ("sticky", 32, "ssd2677", "ssd2677"),
            ("eego_a4", 16, "uc8179", "uc8179"), ("x4pro", 16, "ssd2677", "uc8279-68"),
            ("x4c", 16, "ssd1677", "ssd1677"), ("x4c", 16, "ssd2677", "uc8279-68"),
            ("x4", 16, "uc8179", "ssd1677"),
        ] {
            let mut options: StartOptions = serde_json::from_value(serde_json::json!({
                "machine": machine, "panel": panel, "wifi": false, "turbo": false, "ghosting": false
            })).unwrap();
            assert!(validate_start(&mut options, (48 - mib) << 20).is_err());
            validate_start(&mut options, mib << 20).unwrap();
            assert_eq!(options.panel, expected);
        }
    }

    #[tokio::test]
    async fn extensionless_download_needs_a_valid_esp_header() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("firmware");
        std::fs::write(&path, b"not firmware").unwrap();
        assert!(check_firmware(&path).is_err());
        std::fs::write(&path, test_app(1)).unwrap();
        assert_eq!(read_image(&path).await.unwrap(), test_app(1));
    }

    #[tokio::test]
    async fn cli_build_and_extensionless_inputs_keep_a_readable_firmware_selection() {
        let dir = tempfile::tempdir().unwrap();
        let build = dir.path().join("build");
        std::fs::create_dir(&build).unwrap();
        let app = build.join("firmware.bin");
        let image = test_app(1);
        std::fs::write(&app, &image).unwrap();
        std::fs::write(build.join("bootloader.bin"), include_bytes!("../../../boot/bootloader-esp32c3.bin")).unwrap();
        let table = flash::partition_table("factory,app,factory,0x20000,1M\n").unwrap();
        let partitions = build.join("partitions.bin");
        std::fs::write(&partitions, &table).unwrap();
        let extensionless = dir.path().join("firmware");
        std::fs::write(&extensionless, &image).unwrap();
        let flash = dir.path().join("flash.bin");
        let settings_path = dir.path().join("settings.json");

        for source in [&build, &extensionless] {
            let prepared = flash::make_flash_with(source, Some("x3"), Some(&partitions)).unwrap();
            std::fs::write(&flash, &prepared.image).unwrap();
            let settings = Settings {
                firmware: Some(automation_firmware(source, &flash).unwrap()),
                ..Settings::default()
            };
            settings.save(&settings_path).unwrap();
            let loaded = Settings::load(&settings_path, &mut Vec::new());
            let selected = loaded.firmware.unwrap();
            // Both attach/setup and Start must be able to use this selection.
            assert!(check_firmware(&selected).is_ok());
            let restarted = read_image(&selected).await.unwrap();
            assert_eq!(restarted.len(), flash::FLASH_SIZE);
            assert_eq!(&restarted[0x8000..0x8000 + table.len()], &table);
            assert_eq!(&restarted[0x20000..0x20000 + image.len()], &image);
            assert_eq!(restarted, prepared.image);
            assert_eq!(firmware::describe(&selected, &restarted).chip, Some(firmware::Chip::C3));
        }
    }

    #[tokio::test]
    async fn cli_file_selection_keeps_the_original_for_rebuilds() {
        let dir = tempfile::tempdir().unwrap();
        let source = dir.path().join("firmware.bin");
        let flash = dir.path().join("flash.bin");
        std::fs::write(&source, test_app(1)).unwrap();
        std::fs::write(&flash, flash::make_flash(&source, None).unwrap().image).unwrap();
        let selected = automation_firmware(&source, &flash).unwrap();
        assert_eq!(selected, std::path::absolute(&source).unwrap());
        let rebuilt = test_app(2);
        std::fs::write(&source, &rebuilt).unwrap();
        assert_eq!(read_image(&selected).await.unwrap(), rebuilt);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn cli_symlink_keeps_its_supported_extension() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("firmware");
        let source = dir.path().join("firmware.bin");
        std::fs::write(&target, test_app(1)).unwrap();
        std::os::unix::fs::symlink(&target, &source).unwrap();
        let selected = automation_firmware(&source, &dir.path().join("unused.bin")).unwrap();
        assert_eq!(selected.extension().unwrap(), "bin");
        assert_eq!(read_image(&selected).await.unwrap(), test_app(1));
    }

    #[test]
    fn cli_fallback_requires_an_available_prepared_image() {
        let dir = tempfile::tempdir().unwrap();
        assert!(automation_firmware(dir.path(), &dir.path().join("missing.bin")).is_err());
    }
}

#[cfg(test)]
mod card_tests {
    use super::*;

    #[test]
    fn missing_saved_card_falls_back_and_names_both_paths() {
        let dir = tempfile::tempdir().unwrap();
        // Exercise a spelling that canonicalization changes on every platform.
        let data = dir.path().join(".");
        let missing = data.join("missing.img");
        let default = data.join("sd.img");
        let mut settings = Settings { card: Some(missing.clone()), ..Settings::default() };
        let mut problems = Vec::new();
        let mut notices = Vec::new();
        let card = startup_card(&mut settings, &data, &dir.path().join("locks"), &mut problems, &mut notices).unwrap();
        assert_eq!(card.path, card_key(&default));
        assert_eq!(settings.card.as_ref(), Some(&card.path));
        assert_eq!(sd::list(&card.path, "/").unwrap().fs_type, "FAT32");
        assert!(problems.is_empty());
        assert!(notices.iter().any(|p| p.contains(missing.to_str().unwrap()) && p.contains(card.path.to_str().unwrap())));
    }

    #[test]
    fn existing_invalid_or_locked_card_does_not_fall_back() {
        let dir = tempfile::tempdir().unwrap();
        let saved = dir.path().join("chosen.img");
        let locks = dir.path().join("locks");
        let mut settings = Settings { card: Some(saved.clone()), ..Settings::default() };
        std::fs::write(&saved, b"invalid").unwrap();
        let mut problems = Vec::new();
        let mut notices = Vec::new();
        assert!(startup_card(&mut settings, dir.path(), &locks, &mut problems, &mut notices).is_none());
        assert!(!dir.path().join("sd.img").exists());
        sd::create_blank(&saved).unwrap();
        let _held = reserve(&locks, &saved).unwrap();
        assert!(startup_card(&mut settings, dir.path(), &locks, &mut problems, &mut notices).is_none());
        assert!(!dir.path().join("sd.img").exists());
        assert_eq!(settings.card, Some(saved));
        assert_eq!(problems.len(), 2);
        assert!(notices.is_empty());
    }

    #[test]
    fn missing_default_is_recreated_without_missing_card_notice() {
        let dir = tempfile::tempdir().unwrap();
        let mut settings = Settings { card: Some(dir.path().join("sd.img")), ..Settings::default() };
        let mut problems = Vec::new();
        let mut notices = Vec::new();
        assert!(startup_card(&mut settings, dir.path(), &dir.path().join("locks"), &mut problems, &mut notices).is_some());
        assert!(problems.is_empty());
        assert!(notices.is_empty());
    }
}
