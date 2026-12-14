use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;

use crate::model::ExtractedSession;

pub const MAX_JSONL_FILE_BYTES: u64 = 128 * 1024 * 1024;

/// append-only JSONL 원본을 한 줄씩 소비하는 순수 추출기.
pub trait LineExtractor: Send {
    fn consume_line(&mut self, pos: usize, line: &str);
    fn finish(&self) -> ExtractedSession;
    fn clear(&mut self);
}

/// 파일 offset과 아직 newline이 닫히지 않은 tail을 보관하는 읽기 상태.
/// 대화 본문은 extractor가 메모리에만 들고, 이 struct는 바이트 상태만 갖는다.
pub struct JsonlMemory {
    pub extractor: Box<dyn LineExtractor>,
    pub offset: u64,
    line_no: usize,
    partial: Vec<u8>,
    eof_finalized: bool,
}

impl JsonlMemory {
    pub fn new(extractor: Box<dyn LineExtractor>) -> Self {
        Self {
            extractor,
            offset: 0,
            line_no: 0,
            partial: Vec::new(),
            eof_finalized: false,
        }
    }

    pub fn consume_file(&mut self, path: &Path, process_tail: bool) -> std::io::Result<bool> {
        let len = path.metadata()?.len();
        if len < self.offset || (self.eof_finalized && len > self.offset) {
            // truncate/rotation 또는 finalized tail 뒤 append — 누적 상태를 믿을 수 없어 처음부터 다시 읽는다.
            self.extractor.clear();
            self.offset = 0;
            self.line_no = 0;
            self.partial.clear();
            self.eof_finalized = false;
        }
        // append 누적분도 같은 상한 — offset 이후 read_to_end가 무제한 적재되지 않게 한다.
        if len > MAX_JSONL_FILE_BYTES {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "jsonl session exceeds 128MiB safety limit",
            ));
        }
        if len == self.offset {
            if process_tail && !self.partial.is_empty() && !self.eof_finalized {
                let line = String::from_utf8_lossy(&self.partial).into_owned();
                let pos = self.line_no;
                self.line_no += 1;
                self.extractor
                    .consume_line(pos, line.trim_end_matches('\r'));
                self.partial.clear();
                self.eof_finalized = true;
                return Ok(true);
            }
            return Ok(false);
        }

        let mut file = File::open(path)?;
        file.seek(SeekFrom::Start(self.offset))?;
        let mut appended = Vec::new();
        file.read_to_end(&mut appended)?;
        // metadata로 잡은 len은 read 사이에 자란 만큼 낡았다 — 실제로 소비한
        // 바이트만큼 전진해야 append 경합에서 꼬리를 다시 읽지 않는다(중복 턴 방지).
        self.offset += appended.len() as u64;
        if appended.is_empty() && self.partial.is_empty() {
            return Ok(false);
        }

        let mut buffer = std::mem::take(&mut self.partial);
        buffer.extend_from_slice(&appended);
        let mut start = 0usize;
        let mut consumed_any = false;
        for (idx, byte) in buffer.iter().enumerate() {
            if *byte != b'\n' {
                continue;
            }
            let mut line = &buffer[start..idx];
            if line.last() == Some(&b'\r') {
                line = &line[..line.len() - 1];
            }
            let text = String::from_utf8_lossy(line).into_owned();
            let pos = self.line_no;
            self.line_no += 1;
            self.extractor.consume_line(pos, &text);
            consumed_any = true;
            start = idx + 1;
        }
        self.partial = buffer[start..].to_vec();
        if process_tail && !self.partial.is_empty() && !self.eof_finalized {
            let line = String::from_utf8_lossy(&self.partial).into_owned();
            let pos = self.line_no;
            self.line_no += 1;
            self.extractor
                .consume_line(pos, line.trim_end_matches('\r'));
            self.partial.clear();
            self.eof_finalized = true;
            consumed_any = true;
        }
        Ok(consumed_any)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    type SharedLines = std::sync::Arc<std::sync::Mutex<Vec<String>>>;

    struct TestExtractor {
        lines: SharedLines,
    }

    impl LineExtractor for TestExtractor {
        fn consume_line(&mut self, pos: usize, line: &str) {
            self.lines
                .lock()
                .expect("lines lock")
                .push(format!("{pos}:{line}"));
        }

        fn finish(&self) -> ExtractedSession {
            ExtractedSession::default()
        }

        fn clear(&mut self) {
            self.lines.lock().expect("lines lock").clear();
        }
    }

    fn memory() -> (JsonlMemory, SharedLines) {
        let lines = SharedLines::default();
        (
            JsonlMemory::new(Box::new(TestExtractor {
                lines: lines.clone(),
            })),
            lines,
        )
    }

    fn lines(lines: &SharedLines) -> Vec<String> {
        lines.lock().expect("lines lock").clone()
    }

    #[test]
    fn reads_only_appended_complete_lines() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.jsonl");
        std::fs::write(&path, "one\n").unwrap();
        let (mut memory, seen) = memory();
        assert!(memory.consume_file(&path, false).unwrap());
        assert_eq!(memory.offset, 4);

        let mut file = std::fs::OpenOptions::new()
            .append(true)
            .open(&path)
            .unwrap();
        writeln!(file, "two").unwrap();
        assert!(memory.consume_file(&path, false).unwrap());
        assert_eq!(memory.offset, 8);
        assert_eq!(lines(&seen), vec!["0:one", "1:two"]);
    }

    #[test]
    fn partial_line_is_held_until_newline() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.jsonl");
        std::fs::write(&path, "one\npart").unwrap();
        let (mut memory, seen) = memory();
        assert!(memory.consume_file(&path, false).unwrap());
        assert_eq!(memory.offset, 8);
        // newline이 없는 tail은 소비하지 않는다. 파일을 더 쓰면 이어붙는다.
        let mut file = std::fs::OpenOptions::new()
            .append(true)
            .open(&path)
            .unwrap();
        writeln!(file, "ial").unwrap();
        assert!(memory.consume_file(&path, false).unwrap());
        assert_eq!(lines(&seen), vec!["0:one", "1:partial"]);
    }

    #[test]
    fn settled_tail_can_be_consumed_once() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.jsonl");
        std::fs::write(&path, "one").unwrap();
        let (mut memory, seen) = memory();
        assert!(memory.consume_file(&path, true).unwrap());
        assert!(!memory.consume_file(&path, true).unwrap());
        assert_eq!(lines(&seen), vec!["0:one"]);
    }

    #[test]
    fn truncation_resets_extractor_and_offset() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.jsonl");
        std::fs::write(&path, "one\ntwo\nthree\n").unwrap();
        let (mut memory, seen) = memory();
        memory.consume_file(&path, false).unwrap();
        std::fs::write(&path, "new\n").unwrap();
        memory.consume_file(&path, false).unwrap();
        assert_eq!(memory.offset, 4);
        assert_eq!(lines(&seen), vec!["0:new"]);
    }

    #[test]
    fn oversized_initial_file_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.jsonl");
        let file = std::fs::File::create(&path).unwrap();
        file.set_len(MAX_JSONL_FILE_BYTES + 1).unwrap();
        let (mut memory, _seen) = memory();
        assert!(memory.consume_file(&path, false).is_err());
    }

    #[test]
    fn append_past_limit_is_rejected_without_reading() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s.jsonl");
        std::fs::write(&path, "a\n").unwrap();
        let (mut memory, _seen) = memory();
        memory.consume_file(&path, false).unwrap();
        let file = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
        file.set_len(MAX_JSONL_FILE_BYTES + 1).unwrap();
        assert!(memory.consume_file(&path, false).is_err());
    }
}
