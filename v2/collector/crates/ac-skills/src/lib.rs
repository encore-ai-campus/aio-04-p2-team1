//! Local skill inventory and safe path resolution.

pub mod git_evidence;
pub mod inspection;
pub mod inventory;
pub mod ops;
pub mod pathjail;

pub use git_evidence::{upstream_evidence, UpstreamEvidence};
pub use inspection::{inspect_skill_dir, inspection_enabled};
pub use inventory::{package_digest, scan_skill_dir, scan_source, SkillItem, SkillSource};
pub use ops::{run_op, OpOutcome, OpStatus};
pub use pathjail::{resolve_skill_path, PathJailError};
