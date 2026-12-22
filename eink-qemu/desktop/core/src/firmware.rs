//! What the firmware card shows about a firmware file: its chip, the devices
//! that take it, its version, and the ELF built with it.

use crate::heap::app_descs;
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

/// ESP image chip IDs (esp_app_format.h).
const CHIP_C3: u16 = 5;
const CHIP_S3: u16 = 9;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub enum Chip {
    #[serde(rename = "ESP32-C3")]
    C3,
    #[serde(rename = "ESP32-S3")]
    S3,
}

impl Chip {
    pub fn from_id(id: u16) -> Option<Self> {
        match id {
            CHIP_C3 => Some(Self::C3),
            CHIP_S3 => Some(Self::S3),
            _ => None,
        }
    }

    fn hint(self, path: &Path, remembered: Option<&str>, size: usize) -> Option<&'static str> {
        if let Some(&device) = self.devices().iter().find(|&&d| Some(d) == remembered) {
            return Some(device);
        }
        if self == Self::S3 && size > crate::flash::FLASH_SIZE {
            return Some("sticky");
        }
        self.filename_device(path)
    }

    pub fn device(self, path: &Path, remembered: Option<&str>, size: usize) -> &'static str {
        self.hint(path, remembered, size).unwrap_or(self.devices()[0])
    }

    /// Consult the active application only when metadata is inconclusive.
    pub fn image_device(self, path: &Path, remembered: Option<&str>, image: &[u8]) -> &'static str {
        if let Some(board) = self.hint(path, remembered, image.len()) {
            return board;
        }
        if self == Self::S3 {
            let app = crate::flash::boot_app(image);
            if let Some(board) = crate::profiles::s3_board(app) {
                return board;
            }
            let project = app.get(80..112).and_then(|s| s.split(|&b| b == 0).next());
            if project == Some(crate::profiles::SEEED.detect.project.as_bytes()) {
                return "sticky";
            }
            if crate::profiles::eego_profile(image).is_some() {
                return "eego_a4";
            }
        }
        self.devices()[0]
    }

    /// A missing hint should never cause a warning about a default device.
    pub fn filename_device(self, path: &Path) -> Option<&'static str> {
        let name = path.file_name().unwrap_or_default().to_string_lossy();
        let tokens: Vec<_> = name.split(|c: char| !c.is_ascii_alphanumeric()).filter(|s| !s.is_empty()).collect();
        let has = |token: &str| tokens.iter().any(|t| t.eq_ignore_ascii_case(token));
        match self {
            Self::C3 if has("x3") => Some("x3"),
            Self::C3 if has("x4") => Some("x4"),
            Self::S3 if has("picco") => Some("picco"),
            Self::S3 if has("sticky") => Some("sticky"),
            Self::S3 if has("eego") || has("eegoread") => Some("eego_a4"),
            Self::S3 if has("x4pro") => Some("x4pro"),
            Self::S3 if has("x4c") || has("x4cla") || has("x4classic") ||
                tokens.windows(2).any(|pair| pair[0].eq_ignore_ascii_case("x4") && pair[1].eq_ignore_ascii_case("classic")) => Some("x4c"),
            _ => None,
        }
    }

    /// The devices that run this chip's firmware, the default first.
    pub fn devices(self) -> &'static [&'static str] {
        match self {
            Chip::C3 => &["x3", "x4"],
            Chip::S3 => &["x4pro", "x4c", "picco", "eego_a4", "sticky"],
        }
    }
}

/// The chip a firmware file is for: an ESP image's header names it; an
/// .xota update is always the X4 Pro's.
pub fn chip(path: &Path, image: &[u8]) -> Option<Chip> {
    if path.extension().is_some_and(|e| e.eq_ignore_ascii_case("xota")) {
        return Some(Chip::S3);
    }
    if image.first() != Some(&0xE9) {
        return None;
    }
    Chip::from_id(u16::from_le_bytes([*image.get(12)?, *image.get(13)?]))
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FirmwareInfo {
    pub path: String,
    pub name: String,
    pub size: u64,
    /// The folder holding it, the home folder written as ~.
    pub folder: String,
    /// That folder's own name, which tells builds apart (`.pio/build/x4pro`).
    pub parent: String,
    /// Modification time, milliseconds since the epoch.
    pub modified: Option<u64>,
    pub chip: Option<Chip>,
    /// The app descriptor's version and project name.
    pub version: Option<String>,
    pub project: Option<String>,
}

fn text(field: &[u8]) -> Option<String> {
    let end = field.iter().position(|&b| b == 0).unwrap_or(field.len());
    let text = String::from_utf8_lossy(&field[..end]).trim().to_string();
    (!text.is_empty()).then_some(text)
}

pub fn home_relative(path: &Path) -> String {
    if let Some(rest) = std::env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" })
        .and_then(|home| path.strip_prefix(home).ok().map(Path::to_path_buf))
    {
        return Path::new("~").join(rest).to_string_lossy().into_owned();
    }
    path.to_string_lossy().into_owned()
}

pub fn parent_name(path: &Path) -> String {
    path.parent().and_then(Path::file_name).map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

pub fn describe(path: &Path, image: &[u8]) -> FirmwareInfo {
    let meta = std::fs::metadata(path).ok();
    let desc = app_descs(image).into_iter().next();
    FirmwareInfo {
        path: path.to_string_lossy().into_owned(),
        name: path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default(),
        size: meta.as_ref().map_or(image.len() as u64, |m| m.len()),
        folder: path.parent().map(home_relative).unwrap_or_default(),
        parent: parent_name(path),
        modified: meta
            .and_then(|m| m.modified().ok())
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_millis() as u64),
        chip: chip(path, image),
        version: desc.and_then(|d| text(&d[16..48])),
        project: desc.and_then(|d| text(&d[48..80])),
    }
}

/// ELFs that may have been built with `firmware`, best first: the same
/// name with .elf, then PlatformIO's and ESP-IDF's firmware.elf beside it.
pub fn elf_candidates(firmware: &Path) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let Some(dir) = firmware.parent() else { return found };
    let mut names = Vec::new();
    if let Some(stem) = firmware.file_stem() {
        let mut name = stem.to_os_string();
        name.push(".elf");
        names.push(name);
    }
    names.push("firmware.elf".into());
    for name in names {
        let path = dir.join(name);
        if path.is_file() && !found.contains(&path) {
            found.push(path);
        }
    }
    found
}

#[cfg(test)]
mod tests {
    use super::*;

    fn app(chip: u16, version: &str) -> Vec<u8> {
        let mut image = vec![0u8; 32 + 256];
        image[0] = 0xE9;
        image[12..14].copy_from_slice(&chip.to_le_bytes());
        image[32..36].copy_from_slice(&0xABCD_5432u32.to_le_bytes());
        image[48..48 + version.len()].copy_from_slice(version.as_bytes());
        image
    }

    #[test]
    fn chooses_device_from_filename_or_saved_choice() {
        for (chip, path, remembered, expected) in [
            (Chip::C3, "crosspoint-1.6.5-x3.bin", None, "x3"),
            (Chip::C3, "crosspoint-1.6.5-x4.bin", None, "x4"),
            (Chip::C3, "crosspoint-1.6.5-x3-x4.bin", None, "x3"),
            (Chip::C3, "CROSSPOINT_X4.BIN", None, "x4"),
            (Chip::C3, "crosspoint-x4pro.bin", None, "x3"),
            (Chip::C3, "/build/x4/firmware.bin", None, "x3"),
            (Chip::C3, "/build/x3/firmware-x4.bin", None, "x4"),
            (Chip::C3, "picco.bin", None, "x3"),
            (Chip::S3, "firmware.bin", None, "x4pro"),
            (Chip::S3, "firmware-PICCO.bin", None, "picco"),
            (Chip::S3, "/build/picco/firmware.bin", None, "x4pro"),
            (Chip::S3, "firmware-x3-x4.bin", None, "x4pro"),
            (Chip::C3, "x4.bin", Some("x3"), "x3"),
            (Chip::C3, "x3.bin", Some("x4"), "x4"),
            (Chip::S3, "picco.bin", Some("x4pro"), "x4pro"),
            (Chip::C3, "x4.bin", Some("picco"), "x4"),
            (Chip::C3, "x4.bin", Some("auto"), "x4"),
        ] {
            assert_eq!(chip.device(Path::new(path), remembered, 0), expected, "{chip:?} {path} {remembered:?}");
        }
    }

    #[test]
    fn generic_download_names_use_the_boot_app() {
        for (marker, board) in [("EEGOREADER-A4\0airpage.eegoread.cn\0", "eego_a4"),
                                ("eegoread_firmware", "eego_a4"), ("reterminal_template", "sticky")] {
            let mut app = vec![0; 128];
            app[80..80 + marker.len()].copy_from_slice(marker.as_bytes());
            assert_eq!(Chip::S3.image_device(Path::new("firmware"), None, &app), board);
            assert_eq!(Chip::S3.image_device(Path::new("x4pro.bin"), None, &app), "x4pro");
            assert_eq!(Chip::C3.image_device(Path::new("firmware"), None, &app), "x3");
        }
    }

    #[test]
    fn large_s3_image_takes_precedence_over_filename() {
        let path = Path::new("picco.bin");
        assert_eq!(Chip::S3.device(path, None, 16 << 20), "picco");
        assert_eq!(Chip::S3.device(path, None, (16 << 20) + 1), "sticky");
        assert_eq!(Chip::S3.device(path, Some("x4pro"), 32 << 20), "x4pro");
    }

    #[test]
    fn shared_device_cases() {
        #[derive(serde::Deserialize)]
        struct Cases {
            prefixes: Vec<String>,
            remembered: Vec<Option<String>>,
            names: Vec<[String; 3]>,
            markers: Vec<[String; 2]>,
        }
        let cases: Cases = serde_json::from_str(include_str!("../../../tests/device-cases.json")).unwrap();
        for [marker, expected] in cases.markers {
            let mut image = vec![0; 32];
            image[..2].copy_from_slice(&[0xe9, 1]);
            image[28..32].copy_from_slice(&(marker.len() as u32).to_le_bytes());
            image.extend_from_slice(marker.as_bytes());
            image.extend_from_slice(b"CROSSPOINT-BOARD-V1:x4c;");
            let app = &image;
            assert_eq!(Chip::S3.image_device(Path::new("app.bin"), None, app), expected);
            assert_eq!(Chip::S3.image_device(Path::new("picco.bin"), None, app), "picco");
            assert_eq!(Chip::C3.image_device(Path::new("app.bin"), None, app), "x3");
            image[1] = 2; // The second segment is truncated.
            assert_eq!(Chip::S3.image_device(Path::new("app.bin"), None, &image), "x4pro");
        }
        for (index, chip) in [Chip::C3, Chip::S3].into_iter().enumerate() {
            for row in &cases.names {
                for prefix in &cases.prefixes {
                    for remembered in &cases.remembered {
                        let path = format!("{prefix}{}.bin", row[0]);
                        let remembered = remembered.as_deref();
                        let expected = remembered.filter(|d| chip.devices().contains(d)).unwrap_or(&row[index + 1]);
                        assert_eq!(chip.device(Path::new(&path), remembered, 0), expected, "{chip:?} {path} {remembered:?}");
                    }
                }
            }
        }
    }

    #[test]
    fn reads_chip_and_version() {
        let image = app(CHIP_S3, "1.6.5-37-g7394e40f");
        let info = describe(Path::new("/nowhere/x4pro/firmware.bin"), &image);
        assert_eq!(info.chip, Some(Chip::S3));
        assert_eq!(info.version.as_deref(), Some("1.6.5-37-g7394e40f"));
        assert_eq!(info.parent, "x4pro");
        assert_eq!(chip(Path::new("a.bin"), &app(CHIP_C3, "")), Some(Chip::C3));
        assert_eq!(chip(Path::new("a.xota"), b"XOTA"), Some(Chip::S3));
        assert_eq!(chip(Path::new("a.bin"), b"nope"), None);
    }

    #[test]
    fn finds_elfs_beside_the_firmware() {
        let dir = std::env::temp_dir().join(format!("eink-qemu-elf-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("firmware.elf"), b"").unwrap();
        std::fs::write(dir.join("app.elf"), b"").unwrap();
        assert_eq!(elf_candidates(&dir.join("app.bin")), [dir.join("app.elf"), dir.join("firmware.elf")]);
        assert_eq!(elf_candidates(&dir.join("firmware.bin")), [dir.join("firmware.elf")]);
        assert!(elf_candidates(&dir.join("other/x.bin")).is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
