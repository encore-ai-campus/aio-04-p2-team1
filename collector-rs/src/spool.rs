//! 내구성 있는 전송 스풀 — 크래시·재시작 후에도 미전송 이벤트를 보존한다.
//!
//! 구현: 디렉터리에 배치 1건 = 파일 1개. 임시 파일 `.tmp-*`에 먼저 쓰고 같은
//! 디렉터리 안에서 `rename`으로 원자적 교체해 부분 기록이 노출되지 않는다.
//! ack된 배치만 삭제한다. Windows/macOS 동일 동작(추가 의존성 없음).
//!
//! 파일명은 `{seq:020}.batch` — 제로 패딩이라 사전순 정렬 = seq 정렬이다.
//! `max_items`/`max_bytes`가 0이면 해당 상한은 무제한이다. 상한을 넘으면 가장
//! 오래된 항목(가장 작은 seq)부터 삭제하고 그 수를 stderr에 기록한다.
//!
//! 각 배치는 서버 `Idempotency-Key`로 쓸 uuid v4를 `{seq:020}.id`에 영속한다.
//! seq는 스풀이 비면 1로 되돌아가므로 seq만으로 키를 만들면 재사용된다 —
//! id는 배치 생성 시 발급해 ack까지 고정하고, 재전송에도 같은 값을 쓴다.

use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;

use anyhow::{Context, Result};
use uuid::Uuid;

/// 배치 파일 접미사.
const SUFFIX: &str = ".batch";
/// 배치 id 파일 접미사.
const ID_SUFFIX: &str = ".id";
/// seq 제로 패딩 자릿수.
const PAD: usize = 20;
/// 임시 파일 접두사(크래시 잔재 정리 대상).
const TMP_PREFIX: &str = ".tmp-";

static TMP_COUNTER: AtomicU64 = AtomicU64::new(0);

/// 스풀에 쌓인 미전송 배치 1건.
pub struct SpoolItem {
    /// 단조 증가 순번. 파일명 정렬 순서와 같다.
    pub seq: u64,
    /// 배치 파일의 절대 경로.
    pub path: PathBuf,
    /// 배치 본문.
    pub bytes: Vec<u8>,
    /// 서버 멱등 키(uuid v4). 배치마다 1회 발급되어 ack까지 유지된다.
    pub id: String,
}

/// 스풀 현재 상태.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SpoolStats {
    /// 보관 중인 배치 수.
    pub items: usize,
    /// 보관 중인 배치 본문 바이트 합.
    pub bytes: u64,
}

/// 내구성 있는 전송 스풀.
///
/// 같은 디렉터리를 여러 프로세스가 동시에 쓰는 용도가 아니다(수집기 1개 전제).
/// 프로세스 내부 `enqueue` 호출은 직렬화된다.
pub struct Spool {
    dir: PathBuf,
    max_items: usize,
    max_bytes: u64,
    /// `enqueue`의 seq 계산·파일 생성을 프로세스 내에서 직렬화한다.
    lock: Mutex<()>,
}

impl Spool {
    /// 디렉터리를 만들고 크래시 잔재 `.tmp-*`를 정리한 뒤 연다.
    pub fn open(dir: &Path, max_items: usize, max_bytes: u64) -> Result<Self> {
        fs::create_dir_all(dir)
            .with_context(|| format!("스풀 디렉터리 생성 실패: {}", dir.display()))?;

        let spool = Self {
            dir: dir.to_path_buf(),
            max_items,
            max_bytes,
            lock: Mutex::new(()),
        };
        spool.cleanup_temps();
        spool.cleanup_orphan_ids();
        Ok(spool)
    }

    /// 배치를 기록하고 그 seq를 돌려준다. 상한을 넘으면 오래된 것부터 지운다.
    pub fn enqueue(&self, payload: &[u8]) -> Result<u64> {
        let _guard = self.lock.lock().unwrap_or_else(|e| e.into_inner());

        let mut seq = self.next_seq()?;
        let tmp = self.temp_path(seq);

        {
            let mut file = File::create(&tmp)
                .with_context(|| format!("스풀 임시 파일 생성 실패: {}", tmp.display()))?;
            file.write_all(payload)
                .with_context(|| format!("스풀 임시 파일 쓰기 실패: {}", tmp.display()))?;
            // rename 전에 본문을 디스크로 내려야 크래시 후에도 내용이 남는다.
            file.sync_all()
                .with_context(|| format!("스풀 임시 파일 fsync 실패: {}", tmp.display()))?;
        }

        // 목적지가 이미 있으면(외부 프로세스가 먼저 씀) 다음 seq로 넘어간다.
        // Windows rename은 기존 대상을 덮어쓰지 못하므로 이 검사가 필수다.
        loop {
            let dest = self.dir.join(batch_name(seq));
            if !dest.exists() {
                match fs::rename(&tmp, &dest) {
                    Ok(()) => break,
                    Err(_) if dest.exists() => { /* 경합 — 다음 seq 재시도 */ }
                    Err(e) => {
                        let _ = fs::remove_file(&tmp);
                        return Err(e).with_context(|| {
                            format!("스풀 rename 실패: {} -> {}", tmp.display(), dest.display())
                        });
                    }
                }
            }
            // 여기 도달: 목적지 선점됨. tmp는 그대로 두고 이름만 바꿔 재시도한다.
            seq = seq.checked_add(1).context("스풀 seq 오버플로")?;
        }

        self.sync_dir();
        // 멱등 키는 배치 생성 시 1회 발급해 ack까지 고정한다. 기록 실패는
        // pending()이 그 자리에서 재발급하므로 적재를 실패시키지 않는다.
        let id = new_id();
        if let Err(err) = self.write_id(seq, &id) {
            eprintln!("[spool] 배치 id 기록 실패(seq={seq}, 다음 읽기에서 재발급): {err:#}");
        }
        self.enforce_caps()?;
        Ok(seq)
    }

    /// 미전송 배치를 seq 오름차순으로 읽는다.
    pub fn pending(&self) -> Result<Vec<SpoolItem>> {
        let mut seqs = self.list_seqs()?;
        seqs.sort_unstable();

        let mut items = Vec::with_capacity(seqs.len());
        for seq in seqs {
            let path = self.dir.join(batch_name(seq));
            let bytes = match fs::read(&path) {
                Ok(bytes) => bytes,
                // 목록 조회 후 다른 경로가 ack/정리했을 수 있다 — 건너뛴다.
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                Err(e) => {
                    return Err(e)
                        .with_context(|| format!("스풀 배치 읽기 실패: {}", path.display()));
                }
            };
            let id = self.batch_id(seq)?;
            items.push(SpoolItem {
                seq,
                path,
                bytes,
                id,
            });
        }
        Ok(items)
    }

    /// 배치를 전송 완료로 표시한다(`.batch`+`.id` 삭제). 이미 없으면 성공으로 본다.
    pub fn ack(&self, seq: u64) -> Result<()> {
        self.remove_files(seq)
    }

    /// 현재 보관 배치 수와 바이트 합.
    pub fn stats(&self) -> Result<SpoolStats> {
        let mut items = 0usize;
        let mut bytes = 0u64;
        for (_, len) in self.list_entries()? {
            items += 1;
            bytes += len;
        }
        Ok(SpoolStats { items, bytes })
    }

    /// 다음 seq = 보관 중 최대 seq + 1 (없으면 1).
    fn next_seq(&self) -> Result<u64> {
        let max = self.list_seqs()?.into_iter().max().unwrap_or(0);
        max.checked_add(1).context("스풀 seq 오버플로")
    }

    /// 상한 초과분을 가장 오래된 항목부터 삭제하고 삭제 수를 기록한다.
    fn enforce_caps(&self) -> Result<usize> {
        let mut entries = self.list_entries()?;
        entries.sort_unstable_by_key(|(seq, _)| *seq);

        let mut total_items = entries.len();
        let mut total_bytes: u64 = entries.iter().map(|(_, len)| *len).sum();
        let mut removed = 0usize;

        for (seq, len) in &entries {
            let over_items = self.max_items != 0 && total_items > self.max_items;
            let over_bytes = self.max_bytes != 0 && total_bytes > self.max_bytes;
            if !over_items && !over_bytes {
                break;
            }
            let path = self.dir.join(batch_name(*seq));
            match self.remove_files(*seq) {
                Ok(()) => {
                    total_items -= 1;
                    total_bytes = total_bytes.saturating_sub(*len);
                    removed += 1;
                }
                Err(e) => {
                    // 다른 프로세스가 잡고 있는 등 — 무한 루프를 피하려고 중단한다.
                    eprintln!(
                        "[spool] 상한 정리 중 삭제 실패(중단): {} — {e:#}",
                        path.display()
                    );
                    break;
                }
            }
        }

        if removed > 0 {
            eprintln!(
                "[spool] 상한 초과: 가장 오래된 {removed}건 삭제 (남은 {total_items}건, {total_bytes} bytes)"
            );
        }
        Ok(removed)
    }

    /// `.batch` 파일만 (seq, 길이)로 모은다. 형식이 다른 파일은 무시한다.
    fn list_entries(&self) -> Result<Vec<(u64, u64)>> {
        let mut out = Vec::new();
        let read = fs::read_dir(&self.dir)
            .with_context(|| format!("스풀 디렉터리 읽기 실패: {}", self.dir.display()))?;
        for entry in read {
            let entry = entry
                .with_context(|| format!("스풀 디렉터리 항목 읽기 실패: {}", self.dir.display()))?;
            let Some(seq) = entry.file_name().to_str().and_then(seq_from_name) else {
                continue;
            };
            let meta = entry.metadata().with_context(|| {
                format!("스풀 메타데이터 읽기 실패: {}", entry.path().display())
            })?;
            if meta.is_file() {
                out.push((seq, meta.len()));
            }
        }
        Ok(out)
    }

    /// `.batch` seq만 모은다.
    fn list_seqs(&self) -> Result<Vec<u64>> {
        Ok(self
            .list_entries()?
            .into_iter()
            .map(|(seq, _)| seq)
            .collect())
    }

    /// 배치의 멱등 키를 읽는다. 없거나 손상됐으면(구버전 스풀·크래시 잔재)
    /// 새 uuid를 발급해 그 자리에서 영속한다 — 재전송해도 키가 바뀌지 않는다.
    fn batch_id(&self, seq: u64) -> Result<String> {
        if let Some(id) = self.read_id(seq)? {
            return Ok(id);
        }
        let id = new_id();
        self.write_id(seq, &id)
            .with_context(|| format!("스풀 배치 id 발급 실패: seq={seq}"))?;
        Ok(id)
    }

    /// `{seq}.id`를 읽는다. 형식이 uuid가 아니면 `None`(손상 취급).
    fn read_id(&self, seq: u64) -> Result<Option<String>> {
        let path = self.dir.join(id_name(seq));
        match fs::read_to_string(&path) {
            Ok(text) => {
                let text = text.trim();
                if Uuid::parse_str(text).is_ok() {
                    Ok(Some(text.to_string()))
                } else {
                    Ok(None)
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(e) => Err(e).with_context(|| format!("스풀 id 읽기 실패: {}", path.display())),
        }
    }

    /// `{seq}.id`를 원자적으로 쓴다(0600, `.tmp-*` 경유 rename).
    fn write_id(&self, seq: u64, id: &str) -> Result<()> {
        let tmp = self.temp_path(seq);
        {
            let mut file = create_private_file(&tmp)?;
            file.write_all(id.as_bytes())
                .with_context(|| format!("스풀 id 쓰기 실패: {}", tmp.display()))?;
            file.sync_all()
                .with_context(|| format!("스풀 id fsync 실패: {}", tmp.display()))?;
        }
        let dest = self.dir.join(id_name(seq));
        // Windows rename은 기존 대상을 덮어쓰지 못한다 — 손상된 id를 교체하는 경우.
        if dest.exists() {
            let _ = fs::remove_file(&dest);
        }
        if let Err(e) = fs::rename(&tmp, &dest) {
            let _ = fs::remove_file(&tmp);
            return Err(e).with_context(|| {
                format!(
                    "스풀 id rename 실패: {} -> {}",
                    tmp.display(),
                    dest.display()
                )
            });
        }
        Ok(())
    }

    /// 배치 1건의 `.batch`와 `.id`를 지운다. 둘 다 없으면 성공.
    fn remove_files(&self, seq: u64) -> Result<()> {
        for path in [self.dir.join(batch_name(seq)), self.dir.join(id_name(seq))] {
            match fs::remove_file(&path) {
                Ok(()) => {}
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                Err(e) => {
                    return Err(e).with_context(|| format!("스풀 삭제 실패: {}", path.display()));
                }
            }
        }
        Ok(())
    }

    /// `.batch` 없는 고아 `.id`를 지운다(ack/상한 정리 중 크래시 잔재).
    fn cleanup_orphan_ids(&self) {
        let Ok(read) = fs::read_dir(&self.dir) else {
            return;
        };
        for entry in read.flatten() {
            let name = entry.file_name();
            let Some(seq) = name.to_str().and_then(seq_from_id_name) else {
                continue;
            };
            if self.dir.join(batch_name(seq)).exists() {
                continue;
            }
            if let Err(e) = fs::remove_file(entry.path()) {
                if e.kind() != std::io::ErrorKind::NotFound {
                    eprintln!(
                        "[spool] 고아 id 정리 실패: {} — {e}",
                        entry.path().display()
                    );
                }
            }
        }
    }

    /// 크래시 잔재 `.tmp-*`를 지운다(실패는 경고만 — 다음 enqueue에 영향 없음).
    fn cleanup_temps(&self) {
        let Ok(read) = fs::read_dir(&self.dir) else {
            return;
        };
        for entry in read.flatten() {
            let name = entry.file_name();
            let Some(name) = name.to_str() else { continue };
            if !name.starts_with(TMP_PREFIX) {
                continue;
            }
            if let Err(e) = fs::remove_file(entry.path()) {
                if e.kind() != std::io::ErrorKind::NotFound {
                    eprintln!(
                        "[spool] 임시 파일 정리 실패: {} — {e}",
                        entry.path().display()
                    );
                }
            }
        }
    }

    /// rename 후 디렉터리 엔트리도 디스크로 내린다(macOS/Linux만, 최선 노력).
    #[cfg(unix)]
    fn sync_dir(&self) {
        if let Ok(dir) = File::open(&self.dir) {
            let _ = dir.sync_all();
        }
    }

    #[cfg(not(unix))]
    fn sync_dir(&self) {}

    fn temp_path(&self, seq: u64) -> PathBuf {
        let n = TMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        self.dir.join(format!(
            "{TMP_PREFIX}{seq:0width$}-{}-{n}",
            std::process::id(),
            width = PAD
        ))
    }
}

/// 배치 파일명.
fn batch_name(seq: u64) -> String {
    format!("{seq:0width$}{SUFFIX}", width = PAD)
}

/// 배치 id 파일명.
fn id_name(seq: u64) -> String {
    format!("{seq:0width$}{ID_SUFFIX}", width = PAD)
}

/// 새 배치 멱등 키 — 서버 계약 `<uuid>`.
fn new_id() -> String {
    Uuid::new_v4().to_string()
}

/// 0600 권한으로 새 파일을 만든다(소유자만 읽기/쓰기).
fn create_private_file(path: &Path) -> Result<File> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options
        .open(path)
        .with_context(|| format!("스풀 id 임시 파일 생성 실패: {}", path.display()))
}

/// 파일명에서 seq를 파싱한다. 정확히 `{20자리 숫자}.batch`만 인정한다.
fn seq_from_name(name: &str) -> Option<u64> {
    parse_seq(name.strip_suffix(SUFFIX)?)
}

/// `.id` 파일명에서 seq를 파싱한다. 정확히 `{20자리 숫자}.id`만 인정한다.
fn seq_from_id_name(name: &str) -> Option<u64> {
    parse_seq(name.strip_suffix(ID_SUFFIX)?)
}

fn parse_seq(stem: &str) -> Option<u64> {
    if stem.len() != PAD || !stem.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    stem.parse().ok()
}
