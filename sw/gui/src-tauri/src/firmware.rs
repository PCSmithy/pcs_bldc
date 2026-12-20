//! Loaded-firmware backend, owned by the native core: the ELF's DWARF
//! namespace (signal enumeration + resolution) and its embedded build
//! identity. The identity gate compares this ELF identity against the
//! device's reported one. Self-contained: no `crate::` references, so the
//! module also compiles under the integration-test harness.

use std::path::Path;
use std::sync::Mutex;

use object::{Object, ObjectSection};
use tauri::State;

/// Arrays above this element count are enumeration-excluded (the dwarf_map
/// threshold) — keeps the picker to individually-meaningful leaves.
const ENUM_ARRAY_THRESHOLD: usize = 64;

/// Longest identity string read out of an image: 12 hex + '+' + 8 hex + NUL
/// is 22; the cap only guards against a corrupt/missing terminator.
const IDENTITY_READ_CAP: usize = 64;

/// The device's flash: a firmware image is the loadable segments in here.
const FLASH_START: u64 = 0x0800_0000;
const FLASH_END: u64 = 0x0802_0000;

pub struct LoadedFirmware {
    map: dwarf_map::DwarfMap,
    pub build_id: String,
    signal_paths: Vec<String>,
    /// Section ranges of the image with their writability, for the
    /// read-only distinction.
    section_ranges: Vec<(u64, u64, bool)>,
    /// The flash image, from the same read of the file as `build_id`; absent
    /// for a file with nothing to load into flash.
    pub image: Option<Vec<u8>>,
}

#[derive(Default)]
pub struct FirmwareState(pub Mutex<Option<LoadedFirmware>>);

#[derive(serde::Serialize)]
pub struct ElfInfo {
    pub build_id: String,
    pub signal_count: usize,
    /// Size of the firmware image the file holds, absent with none.
    pub image_bytes: Option<usize>,
}

#[derive(serde::Serialize)]
pub struct SignalInfo {
    pub path: String,
    pub kind: String,
    pub size: u32,
    /// True when the signal's storage is a non-writable section (const /
    /// rodata) — it cannot change at runtime.
    pub readonly: bool,
    /// An enum signal's (value, name) enumerators, value-sorted; absent for
    /// every other kind.
    // [impl->app~obs_001~1]
    #[serde(skip_serializing_if = "Option::is_none")]
    pub enums: Option<Vec<(i64, String)>>,
}

/// The image's section ranges with writability, collected once at load so
/// the per-signal read-only check is a range lookup, not an object-file
/// parse.
// [impl->app~obs_006~1]
fn section_ranges(file: &object::File) -> Vec<(u64, u64, bool)> {
    use object::SectionFlags;
    file.sections()
        .filter(|s| s.size() > 0)
        .map(|s| {
            let writable = match s.flags() {
                SectionFlags::Elf { sh_flags } => sh_flags & u64::from(object::elf::SHF_WRITE) != 0,
                SectionFlags::Coff { characteristics } => {
                    characteristics & object::pe::IMAGE_SCN_MEM_WRITE != 0
                }
                // No usable per-section write bit: treat as writable so the
                // exclusion never hides a signal it cannot classify.
                _ => true,
            };
            (s.address(), s.address() + s.size(), writable)
        })
        .collect()
}

/// The flash image of an ELF file's bytes: each loadable segment whose load
/// address lies in flash, at that address, the rest `0xFF` up to the last
/// one's end. The load address is the physical one: initialized data runs
/// in RAM and loads behind the code.
// [impl->app~conn_005~1]
pub fn flash_image(file: &[u8]) -> Option<Vec<u8>> {
    use object::elf::{FileHeader32, PT_LOAD};
    use object::read::elf::{FileHeader, ProgramHeader};
    use object::Endianness;

    let header = FileHeader32::<Endianness>::parse(file).ok()?;
    let endian = header.endian().ok()?;
    let mut image: Vec<u8> = Vec::new();
    for segment in header.program_headers(endian, file).ok()? {
        let start = u64::from(segment.p_paddr(endian));
        let Ok(bytes) = segment.data(endian, file) else { continue };
        let end = start + bytes.len() as u64;
        if segment.p_type(endian) != PT_LOAD || bytes.is_empty() || start < FLASH_START || end > FLASH_END {
            continue;
        }
        let (offset, last) = ((start - FLASH_START) as usize, (end - FLASH_START) as usize);
        if image.len() < last {
            image.resize(last, 0xFF);
        }
        image[offset..last].copy_from_slice(bytes);
    }
    (!image.is_empty()).then_some(image)
}

fn leaf_kind(leaf: dwarf_map::Leaf) -> &'static str {
    use dwarf_map::Scalar;
    match leaf {
        dwarf_map::Leaf::Enum(_) => "enum",
        dwarf_map::Leaf::Scalar(kind) => match kind {
            Scalar::U8 => "u8",
            Scalar::U16 => "u16",
            Scalar::U32 => "u32",
            Scalar::U64 => "u64",
            Scalar::I8 => "i8",
            Scalar::I16 => "i16",
            Scalar::I32 => "i32",
            Scalar::I64 => "i64",
            Scalar::F32 => "f32",
            Scalar::F64 => "f64",
            Scalar::Bool => "bool",
        },
    }
}

/// Read the NUL-terminated identity string at link address `addr` out of the
/// image file's section data (the DWARF may live in a sibling .dSYM, but the
/// bytes live in the image itself).
fn read_identity(object: &object::File, addr: u64) -> Result<String, String> {
    for section in object.sections() {
        let start = section.address();
        if addr < start || addr >= start + section.size() {
            continue;
        }
        let data = section
            .data()
            .map_err(|e| format!("read section data: {e}"))?;
        let offset = (addr - start) as usize;
        if offset >= data.len() {
            break; // a NOBITS section (.bss) carries no file data
        }
        let slice = &data[offset..data.len().min(offset + IDENTITY_READ_CAP)];
        let len = slice
            .iter()
            .position(|&b| b == 0)
            .ok_or("identity string is unterminated")?;
        return String::from_utf8(slice[..len].to_vec())
            .map_err(|_| "identity string is not UTF-8".to_string());
    }
    Err("identity address lies outside every section with file data".to_string())
}

impl LoadedFirmware {
    pub fn load(path: &Path) -> Result<Self, String> {
        let map = dwarf_map::DwarfMap::from_lib_path(path)
            .map_err(|e| format!("parse DWARF from {}: {e}", path.display()))?;
        let addr = map.var_addr("lib_build_identityString").ok_or_else(|| {
            format!(
                "{} carries no lib_build_identityString — rebuild the firmware \
                 (builds before the identity anchor cannot be gate-checked)",
                path.display()
            )
        })?;
        let image = std::fs::read(path).map_err(|e| format!("read {}: {e}", path.display()))?;
        let object = object::File::parse(&*image).map_err(|e| format!("parse image: {e}"))?;
        let build_id = read_identity(&object, addr)?;
        let sections = section_ranges(&object);
        let flash = flash_image(&image);
        let enumeration = map.enumerate_leaves(ENUM_ARRAY_THRESHOLD, &[]);
        Ok(Self {
            map,
            build_id,
            signal_paths: enumeration.paths,
            section_ranges: sections,
            image: flash,
        })
    }

    /// Full link address of a resolvable path (no watch-size constraint, no
    /// device-width cast — the readonly lookup needs the whole address).
    /// Consumed only by the firmware_backend integration harness, which
    /// compiles this module via #[path]; the app binary sees it as dead.
    #[allow(dead_code)]
    pub fn resolve_addr(&self, path: &str) -> Option<u64> {
        self.map.resolve(path).map(|(addr, _)| addr)
    }

    /// True when `addr` lies in a section without the write flag. An address
    /// outside every known section reports writable — unknown placement must
    /// never hide a signal.
    pub fn is_readonly(&self, addr: u64) -> bool {
        self.section_ranges
            .iter()
            .find(|&&(start, end, _)| addr >= start && addr < end)
            .is_some_and(|&(_, _, writable)| !writable)
    }

    /// Consumed only by the firmware_backend integration harness, which
    /// compiles this module via #[path]; the app binary sees it as dead.
    #[allow(dead_code)]
    pub fn signal_paths(&self) -> &[String] {
        &self.signal_paths
    }

    /// An enum leaf's (value, name) enumerators, value-sorted in the wire's
    /// unsigned domain. `None` for scalar leaves.
    // [impl->app~obs_001~1]
    pub fn enumerators(&self, leaf: dwarf_map::Leaf) -> Option<Vec<(i64, String)>> {
        match leaf {
            dwarf_map::Leaf::Enum(off) => {
                let size = self.map.enum_size(off).unwrap_or(4);
                self.map.enumerators(off).map(|e| wrap_enumerators(size, e))
            }
            dwarf_map::Leaf::Scalar(_) => None,
        }
    }

    /// Resolve a signal path to its full link address, byte size, and leaf
    /// type; leaves outside the 1..8-byte watch range are rejected.
    pub fn resolve_leaf(&self, path: &str) -> Result<(u64, u32, dwarf_map::Leaf), String> {
        let (addr, leaf) = self
            .map
            .resolve(path)
            .ok_or_else(|| format!("{path}: not a resolvable signal"))?;
        let size = self
            .map
            .leaf_size(leaf)
            .ok_or_else(|| format!("{path}: unknown size"))?;
        if size == 0 || size > 8 {
            return Err(format!(
                "{path}: {size}-byte leaf is outside the 1..8-byte watch range"
            ));
        }
        Ok((addr, size as u32, leaf))
    }

    /// [`resolve_leaf`](Self::resolve_leaf) narrowed to the device's 32-bit
    /// address space (link-time == runtime on this MCU) — never truncated.
    pub fn resolve_watch(&self, path: &str) -> Result<(u32, u32, dwarf_map::Leaf), String> {
        let (addr, size, leaf) = self.resolve_leaf(path)?;
        let address = u32::try_from(addr)
            .map_err(|_| format!("{path}: address {addr:#x} exceeds the device's 32-bit space"))?;
        Ok((address, size, leaf))
    }
}

/// Reinterpret enumerator values into the unsigned domain of the enum's
/// byte size, re-sorted. DWARF parses enumerator constants signed-first
/// (a 1-byte `0x80` arrives as -128), but trace samples decode zero-extended
/// — the display map must live in the wire's domain or negative enumerators
/// never match a sample. 8-byte enums pass through (no wider domain to
/// wrap into).
fn wrap_enumerators(size: u64, mut enums: Vec<(i64, String)>) -> Vec<(i64, String)> {
    if size < 8 {
        let mask = (1i64 << (8 * size)) - 1;
        for e in &mut enums {
            e.0 &= mask;
        }
        enums.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    }
    enums
}

/// The identity gate: exact equality — no prefix or dirty-suffix tolerance.
// [impl->app~obs_002~1]
pub fn identity_matches(device_build_id: &str, elf_build_id: &str) -> bool {
    device_build_id == elf_build_id
}

/// Stays synchronous: the whole parse is ~11 ms in a release build, well
/// inside a main-thread command.
// [impl->app~obs_001~1]
#[tauri::command]
pub fn load_elf(state: State<FirmwareState>, path: String) -> Result<ElfInfo, String> {
    let loaded = LoadedFirmware::load(Path::new(&path))?;
    let info = ElfInfo {
        build_id: loaded.build_id.clone(),
        signal_count: loaded.signal_paths.len(),
        image_bytes: loaded.image.as_ref().map(Vec::len),
    };
    *state.0.lock().map_err(|_| "firmware state poisoned")? = Some(loaded);
    Ok(info)
}

// [impl->app~obs_001~1]
#[tauri::command]
pub fn list_signals(
    state: State<FirmwareState>,
    filter: String,
    limit: usize,
) -> Result<Vec<SignalInfo>, String> {
    let guard = state.0.lock().map_err(|_| "firmware state poisoned")?;
    let firmware = guard.as_ref().ok_or("no firmware ELF loaded")?;
    let needle = filter.to_lowercase();
    Ok(firmware
        .signal_paths
        .iter()
        .filter(|p| needle.is_empty() || p.to_lowercase().contains(&needle))
        .filter_map(|p| {
            let (addr, leaf) = firmware.map.resolve(p)?;
            let size = firmware.map.leaf_size(leaf)? as u32;
            let enums = firmware.enumerators(leaf);
            Some(SignalInfo {
                path: p.clone(),
                kind: leaf_kind(leaf).to_string(),
                size,
                readonly: firmware.is_readonly(addr),
                enums,
            })
        })
        .take(limit)
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A little-endian ELF32 of `segments`: (type, physical address, bytes).
    fn elf32(segments: &[(u32, u32, &[u8])]) -> Vec<u8> {
        const EHDR: usize = 52;
        const PHDR: usize = 32;
        let mut file = vec![0u8; EHDR + PHDR * segments.len()];
        file[..7].copy_from_slice(&[0x7F, b'E', b'L', b'F', 1, 1, 1]);
        file[16..18].copy_from_slice(&2u16.to_le_bytes()); // ET_EXEC
        file[18..20].copy_from_slice(&40u16.to_le_bytes()); // EM_ARM
        file[20..24].copy_from_slice(&1u32.to_le_bytes());
        file[28..32].copy_from_slice(&(EHDR as u32).to_le_bytes()); // e_phoff
        file[40..42].copy_from_slice(&(EHDR as u16).to_le_bytes());
        file[42..44].copy_from_slice(&(PHDR as u16).to_le_bytes());
        file[44..46].copy_from_slice(&(segments.len() as u16).to_le_bytes());
        for (i, &(kind, paddr, bytes)) in segments.iter().enumerate() {
            let at = EHDR + PHDR * i;
            let offset = file.len() as u32;
            let size = bytes.len() as u32;
            // p_type, p_offset, p_vaddr (RAM for every segment), p_paddr, p_filesz, p_memsz
            for (field, value) in [kind, offset, 0x2000_0000, paddr, size, size].into_iter().enumerate() {
                file[at + 4 * field..at + 4 * field + 4].copy_from_slice(&value.to_le_bytes());
            }
            file.extend_from_slice(bytes);
        }
        file
    }

    const PT_LOAD: u32 = 1;
    const PT_NOTE: u32 = 4;

    // [test->app~conn_005~1] initialized data that runs in RAM sits in the
    // image at its load address, and the gap before it reads 0xFF.
    #[test]
    fn the_image_holds_each_flash_segment_at_its_load_address() {
        let file = elf32(&[
            (PT_LOAD, 0x0800_0000, &[1, 2, 3, 4]),
            (PT_LOAD, 0x0800_0008, &[9, 8]),
            (PT_NOTE, 0x0800_0010, &[7, 7]),
            (PT_LOAD, 0x2000_0000, &[5, 5]),
        ]);
        assert_eq!(flash_image(&file), Some(vec![1, 2, 3, 4, 0xFF, 0xFF, 0xFF, 0xFF, 9, 8]));
    }

    // [test->app~conn_005~1]
    #[test]
    fn a_file_with_nothing_in_flash_holds_no_image() {
        assert_eq!(flash_image(&elf32(&[(PT_LOAD, 0x2000_0000, &[1, 2])])), None);
        assert_eq!(flash_image(b"MZ not an ELF at all"), None);
    }

    // [test->app~obs_001~1] enumerator values reach the frontend in the
    // wire's unsigned domain: a signed-parsed -1 in a 1-byte enum names the
    // zero-extended sample value 255.
    #[test]
    fn wrap_enumerators_reinterprets_into_the_unsigned_domain() {
        let wrapped = wrap_enumerators(
            1,
            vec![
                (0, "OK".to_string()),
                (-1, "ERR".to_string()),
                (-128, "STATUS".to_string()),
            ],
        );
        assert_eq!(
            wrapped,
            vec![
                (0, "OK".to_string()),
                (128, "STATUS".to_string()),
                (255, "ERR".to_string()),
            ]
        );
        // 8-byte enums pass through: there is no wider domain to wrap into.
        let full = vec![(-1, "ALL".to_string()), (7, "SEVEN".to_string())];
        assert_eq!(wrap_enumerators(8, full.clone()), full);
    }
}
