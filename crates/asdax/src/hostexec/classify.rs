//! AST classification of guest shell commands, ported from AgentENV's
//! `src/sandbox/host_file_exec/classifier.rs`.
//!
//! A command is `Pure` when it only uses a closed list of coreutils-style
//! commands and touches nothing outside the workspace; pure commands can run
//! on the host against the same files (the sandbox root filesystem is a daxfs
//! the host mounts, so both sides see one coherent tree).  Anything else —
//! program execution, command substitution, environment expansion, paths
//! outside the workspace or into the guest's virtual filesystems — is handed
//! back to run in the guest.
//!
//! Adaptations from the AgentENV original:
//!   - the workspace is the whole guest root filesystem (every absolute guest
//!     path maps under the host mount), so `workspace` is "/" and the
//!     outside-workspace check becomes a check for the guest's virtual
//!     filesystems (/proc /sys /dev /run) and the tools bind mount
//!     (/agentenv), which do not exist in the shared image;
//!   - commands may write the workspace (pure + !read_only): host writes land
//!     in the shared daxfs overlay and the guest sees them through
//!     d_revalidate, so writes are routed to the host like reads.

use std::path::{Component, Path, PathBuf};

use tree_sitter::{Node, Parser};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Classification {
    Pure,
    NonPure(&'static str),
    Unknown(&'static str),
}

impl Classification {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Pure => "pure",
            Self::NonPure(_) => "nonpure",
            Self::Unknown(_) => "unknown",
        }
    }

    pub fn reason(self) -> Option<&'static str> {
        match self {
            Self::Pure => None,
            Self::NonPure(reason) | Self::Unknown(reason) => Some(reason),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CommandClassification {
    pub classification: Classification,
    pub read_only: bool,
}

impl CommandClassification {
    fn new(classification: Classification) -> Self {
        Self {
            classification,
            read_only: false,
        }
    }
}

pub struct Classifier {
    workspace: PathBuf,
}

impl Classifier {
    pub fn new(workspace: impl Into<PathBuf>) -> Self {
        Self {
            workspace: workspace.into(),
        }
    }

    pub fn classify_detailed(&self, process: &ProcessStart) -> CommandClassification {
        let Some(script) = shell_script(process) else {
            return CommandClassification::new(Classification::NonPure("unsupported_process"));
        };
        self.classify_script_detailed(script, process.cwd.as_deref())
    }

    #[cfg(test)]
    pub fn classify_script(&self, script: &str, cwd: Option<&str>) -> Classification {
        self.classify_script_detailed(script, cwd).classification
    }

    fn classify_script_detailed(&self, script: &str, cwd: Option<&str>) -> CommandClassification {
        if script.trim().is_empty() {
            return CommandClassification::new(Classification::NonPure("empty_command"));
        }
        let mut parser = Parser::new();
        if parser
            .set_language(&tree_sitter_bash::LANGUAGE.into())
            .is_err()
        {
            return CommandClassification::new(Classification::Unknown("parser_unavailable"));
        }
        let Some(tree) = parser.parse(script, None) else {
            return CommandClassification::new(Classification::Unknown("parse_failed"));
        };
        let root = tree.root_node();
        if root.has_error() {
            return CommandClassification::new(Classification::Unknown("parse_failed"));
        }
        if contains_expansion(root) {
            return CommandClassification::new(Classification::Unknown("unsupported_expansion"));
        }
        let source = script.as_bytes();
        let mut context = Context {
            classifier: self,
            source,
            cwd: cwd.and_then(|path| self.safe_workspace_path(path, None)),
            read_only: true,
        };
        match context.eval(root) {
            Ok(()) => CommandClassification {
                classification: Classification::Pure,
                read_only: context.read_only,
            },
            Err(classification) => CommandClassification::new(classification),
        }
    }

    fn safe_workspace_path(&self, path: &str, cwd: Option<PathBuf>) -> Option<PathBuf> {
        if path.contains('\0') || has_parent_component(path) {
            return None;
        }
        let candidate = if Path::new(path).is_absolute() {
            PathBuf::from(path)
        } else {
            cwd?.join(path)
        };
        if candidate == self.workspace || candidate.starts_with(&self.workspace) {
            Some(candidate)
        } else {
            None
        }
    }

    /// Paths the guest sees but the host mount does not: the virtual
    /// filesystems and the tools bind mount.  Commands touching them must run
    /// in the guest even when every other ingredient is whitelisted.
    fn safe_special_path(&self, path: &str, cwd: Option<&PathBuf>) -> bool {
        path == "/dev/null" || self.safe_workspace_path(path, cwd.cloned()).is_some()
    }
}

/// Guest filesystems that do not exist in the shared image: PID 1 mounts
/// procfs/sysfs/devtmpfs at boot, pivot-init puts tmpfs on /run, and the
/// AgentENV tools drive is bind-mounted at /agentenv.
const GUEST_VIRTUAL_PREFIXES: &[&str] = &["/proc", "/sys", "/dev", "/run", "/agentenv"];

fn touches_guest_virtual_fs(path: &str) -> bool {
    // /dev/null is the sink every shell uses; it exists on the host as well.
    if path == "/dev/null" {
        return false;
    }
    GUEST_VIRTUAL_PREFIXES
        .iter()
        .any(|prefix| path == *prefix || path.starts_with(&format!("{prefix}/")))
}

struct Context<'a> {
    classifier: &'a Classifier,
    source: &'a [u8],
    cwd: Option<PathBuf>,
    read_only: bool,
}

impl Context<'_> {
    fn eval(&mut self, node: Node<'_>) -> Result<(), Classification> {
        match node.kind() {
            "program" | "list" => self.eval_children(node),
            "pipeline" => {
                let cwd = self.cwd.clone();
                let result = self.eval_children(node);
                self.cwd = cwd;
                result
            }
            "command" | "declaration_command" => self.eval_command(node),
            "redirected_statement" => self.eval_redirected(node),
            "negated_command" => self.eval_children(node),
            "comment" => Ok(()),
            "command_substitution"
            | "process_substitution"
            | "expansion"
            | "simple_expansion"
            | "arithmetic_expansion" => Err(Classification::Unknown("unsupported_expansion")),
            _ => Err(Classification::Unknown("unsupported_syntax")),
        }
    }

    fn eval_children(&mut self, node: Node<'_>) -> Result<(), Classification> {
        let mut cursor = node.walk();
        for child in node.named_children(&mut cursor) {
            self.eval(child)?;
        }
        Ok(())
    }

    fn eval_redirected(&mut self, node: Node<'_>) -> Result<(), Classification> {
        let mut cursor = node.walk();
        for child in node.named_children(&mut cursor) {
            match child.kind() {
                "file_redirect" => self.eval_file_redirect(child)?,
                "heredoc_redirect" => {}
                _ => self.eval(child)?,
            }
        }
        Ok(())
    }

    fn eval_file_redirect(&mut self, node: Node<'_>) -> Result<(), Classification> {
        let redirect = node_text(node, self.source);
        let redirect = redirect.trim();
        let operator = redirect.trim_start_matches(|character: char| character.is_ascii_digit());
        let harmless_target = ["/dev/null", ">&1", ">&2"]
            .iter()
            .any(|target| redirect.ends_with(target));
        if (operator.starts_with('>') || operator.starts_with("&>")) && !harmless_target {
            self.read_only = false;
        }
        let mut cursor = node.walk();
        for child in node.named_children(&mut cursor) {
            match child.kind() {
                "word" | "string" | "raw_string" | "concatenation" => {
                    let path = argument_text(child, self.source);
                    if touches_guest_virtual_fs(&path) {
                        return Err(Classification::NonPure("guest_virtual_fs"));
                    }
                    if !self.classifier.safe_special_path(&path, self.cwd.as_ref()) {
                        return Err(Classification::NonPure("outside_workspace"));
                    }
                }
                "file_descriptor" | "number" => {}
                _ => return Err(Classification::Unknown("unsupported_redirect")),
            }
        }
        Ok(())
    }

    fn eval_command(&mut self, node: Node<'_>) -> Result<(), Classification> {
        let mut cursor = node.walk();
        let children: Vec<_> = node.named_children(&mut cursor).collect();
        let name_node = children.iter().find(|child| child.kind() == "command_name");
        let name = if node.kind() == "declaration_command" {
            "export".to_owned()
        } else {
            let Some(name_node) = name_node else {
                return Err(Classification::Unknown("missing_command"));
            };
            node_text(*name_node, self.source)
        };
        if name != "export"
            && children
                .iter()
                .any(|child| matches!(child.kind(), "variable_assignment" | "assignment"))
        {
            return Err(Classification::Unknown("unsupported_assignment"));
        }
        let args: Vec<String> = children
            .iter()
            .filter(|child| {
                !name_node.is_some_and(|name| *name == **child)
                    && matches!(
                        child.kind(),
                        "word"
                            | "string"
                            | "raw_string"
                            | "number"
                            | "concatenation"
                            | "variable_assignment"
                    )
            })
            .map(|child| argument_text(*child, self.source))
            .collect();
        if !is_allowed_command(&name) {
            return Err(Classification::NonPure("unsupported_command"));
        }
        self.validate_arguments(&name, &args)?;
        if name == "cd" {
            self.change_directory(&args)?;
        }
        Ok(())
    }

    fn change_directory(&mut self, args: &[String]) -> Result<(), Classification> {
        if args.len() != 1 {
            return Err(Classification::NonPure("outside_workspace"));
        }
        self.cwd = self
            .classifier
            .safe_workspace_path(&args[0], self.cwd.clone());
        if self.cwd.is_none() {
            return Err(Classification::NonPure("outside_workspace"));
        }
        Ok(())
    }

    fn validate_arguments(&mut self, name: &str, args: &[String]) -> Result<(), Classification> {
        if command_writes_workspace(name, args) {
            self.read_only = false;
        }
        for arg in args {
            if has_parent_component(arg) {
                return Err(Classification::NonPure("outside_workspace"));
            }
            if arg.starts_with('/') {
                if touches_guest_virtual_fs(arg) {
                    return Err(Classification::NonPure("guest_virtual_fs"));
                }
                if !self.classifier.safe_special_path(arg, self.cwd.as_ref()) {
                    return Err(Classification::NonPure("outside_workspace"));
                }
            }
        }
        match name {
            "set" => {
                if args != ["+o", "pipefail"] {
                    return Err(Classification::NonPure("unsupported_shell_option"));
                }
            }
            "export" => {
                if args.is_empty()
                    || args.iter().any(|arg| {
                        !arg.starts_with("PAGER=")
                            && !arg.starts_with("MANPAGER=")
                            && !arg.starts_with("GIT_PAGER=")
                            && !arg.starts_with("LESS=")
                    })
                {
                    return Err(Classification::NonPure("unsupported_environment"));
                }
            }
            "find" => self.validate_find(args)?,
            "xargs" => self.validate_xargs(args)?,
            "grep" => self.validate_relative_operands(name, args, 1)?,
            "sed" => self.validate_relative_operands(name, args, 1)?,
            "cat" | "head" | "tail" | "wc" | "sort" | "tr" | "diff" | "ls" | "rm" | "cp" | "mv"
            | "mkdir" | "patch" => self.validate_relative_operands(name, args, 0)?,
            "cd" | "pwd" | "echo" | "true" => {}
            _ => return Err(Classification::NonPure("unsupported_command")),
        }
        Ok(())
    }

    fn validate_find(&mut self, args: &[String]) -> Result<(), Classification> {
        if self.cwd.is_none()
            && !args.iter().any(|arg| {
                arg.starts_with('/')
                    && self
                        .classifier
                        .safe_workspace_path(arg, self.cwd.clone())
                        .is_some()
            })
        {
            return Err(Classification::NonPure("outside_workspace"));
        }
        let mut index = 0;
        while index < args.len() {
            if args[index] == "-exec" || args[index] == "-execdir" {
                let Some(command) = args.get(index + 1) else {
                    return Err(Classification::Unknown("invalid_find_exec"));
                };
                if !is_allowed_command(command) || command == "find" || command == "xargs" {
                    return Err(Classification::NonPure("unsupported_command"));
                }
                let nested: Vec<String> = args[index + 2..]
                    .iter()
                    .take_while(|arg| arg.as_str() != ";" && arg.as_str() != "+")
                    .cloned()
                    .collect();
                self.validate_arguments(command, &nested)?;
            }
            index += 1;
        }
        Ok(())
    }

    fn validate_xargs(&mut self, args: &[String]) -> Result<(), Classification> {
        let Some((index, command)) = args
            .iter()
            .enumerate()
            .find(|(_, arg)| !arg.starts_with('-'))
        else {
            return Ok(());
        };
        if !is_allowed_command(command) || command == "xargs" {
            return Err(Classification::NonPure("unsupported_command"));
        }
        self.validate_arguments(command, &args[index + 1..])
    }

    fn validate_relative_operands(
        &self,
        name: &str,
        args: &[String],
        leading_non_file: usize,
    ) -> Result<(), Classification> {
        if self.cwd.is_some() {
            return Ok(());
        }
        let operands = operands_after_options(name, args);
        let file_operands = operands.iter().skip(leading_non_file);
        if file_operands.into_iter().any(|arg| !arg.starts_with('/')) {
            return Err(Classification::NonPure("outside_workspace"));
        }
        if name == "ls" && operands.is_empty() {
            return Err(Classification::NonPure("outside_workspace"));
        }
        Ok(())
    }
}

fn contains_expansion(node: Node<'_>) -> bool {
    if matches!(
        node.kind(),
        "command_substitution"
            | "process_substitution"
            | "expansion"
            | "simple_expansion"
            | "arithmetic_expansion"
    ) {
        return true;
    }
    let mut cursor = node.walk();
    node.named_children(&mut cursor).any(contains_expansion)
}

/// One guest process the SDK asked envd to start.  Only the fields the
/// classifier needs are decoded from the Connect JSON request.
#[derive(Debug, Default, serde::Deserialize)]
pub struct ProcessStart {
    pub cmd: String,
    pub args: Vec<String>,
    pub cwd: Option<String>,
}

fn shell_script(process: &ProcessStart) -> Option<&str> {
    if !matches!(
        process.cmd.as_str(),
        "/bin/bash" | "bash" | "/bin/sh" | "sh"
    ) {
        return None;
    }
    match process.args.as_slice() {
        [flag, script] if flag == "-c" => Some(script),
        [login, flag, script] if login == "-l" && flag == "-c" => Some(script),
        _ => None,
    }
}

fn command_writes_workspace(name: &str, args: &[String]) -> bool {
    match name {
        "mkdir" | "rm" | "cp" | "mv" | "patch" => true,
        "sed" => args
            .iter()
            .any(|arg| arg.starts_with("-i") || arg.starts_with("--in-place")),
        "sort" => args
            .iter()
            .any(|arg| arg.starts_with("-o") || arg.starts_with("--output")),
        "find" => args.iter().any(|arg| arg == "-delete"),
        _ => false,
    }
}

fn is_allowed_command(name: &str) -> bool {
    matches!(
        name,
        "cat"
            | "grep"
            | "find"
            | "sed"
            | "head"
            | "tail"
            | "ls"
            | "wc"
            | "sort"
            | "tr"
            | "diff"
            | "cd"
            | "pwd"
            | "echo"
            | "true"
            | "mkdir"
            | "rm"
            | "cp"
            | "mv"
            | "patch"
            | "xargs"
            | "set"
            | "export"
    )
}

fn operands_after_options<'a>(name: &str, args: &'a [String]) -> Vec<&'a String> {
    let mut operands = Vec::new();
    let mut index = 0;
    while index < args.len() {
        let arg = &args[index];
        if arg == "--" {
            operands.extend(args[index + 1..].iter());
            break;
        }
        if arg.starts_with('-') && arg.len() > 1 {
            if option_takes_value(name, arg) {
                index += 1;
            }
        } else {
            operands.push(arg);
        }
        index += 1;
    }
    operands
}

fn option_takes_value(name: &str, option: &str) -> bool {
    match name {
        "grep" => matches!(option, "-A" | "-B" | "-C" | "-m" | "-e" | "-f"),
        "head" | "tail" => matches!(option, "-n" | "-c"),
        "sort" => matches!(option, "-k" | "-t" | "-o"),
        "sed" => matches!(option, "-e" | "-f"),
        _ => false,
    }
}

fn has_parent_component(path: &str) -> bool {
    Path::new(path)
        .components()
        .any(|component| component == Component::ParentDir)
}

fn node_text(node: Node<'_>, source: &[u8]) -> String {
    node.utf8_text(source).unwrap_or_default().to_owned()
}

fn argument_text(node: Node<'_>, source: &[u8]) -> String {
    let text = node_text(node, source);
    if text.len() >= 2
        && ((text.starts_with('\'') && text.ends_with('\''))
            || (text.starts_with('"') && text.ends_with('"')))
    {
        text[1..text.len() - 1].to_owned()
    } else {
        text
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn classify(script: &str) -> Classification {
        Classifier::new("/").classify_script(script, Some("/"))
    }

    #[test]
    fn accepts_trace_file_commands() {
        for command in [
            "cat /testbed/pkg/adapter/awsdynamodbsource/adapter.go",
            "find /testbed -type f -name \"*.go\" | grep -E \"(dynamodb|kinesis|sqs)\" | head -20",
            "sed -n '135,150p' /testbed/pkg/adapter/awsdynamodbsource/adapter.go",
            "cd /testbed && ls -la pkg/adapter/ | grep test",
            "find /testbed -name \"*_test.go\" -path \"*/adapter/*\" | head -10",
            "cat > /tmp/dynamodb_adapter.go <<'EOF'\npackage main\nEOF",
            "wc -l /testbed/patch.txt && tail -20 /testbed/patch.txt",
            "set +o pipefail; export PAGER=cat; cat /testbed/go.mod",
        ] {
            assert_eq!(classify(command), Classification::Pure, "{command}");
        }
    }

    #[test]
    fn distinguishes_read_only_from_workspace_writes() {
        let classifier = Classifier::new("/");
        for command in [
            "cat /testbed/adapter.go",
            "find /testbed -type f | xargs grep TODO",
            "echo ok > /dev/null",
        ] {
            let result = classifier.classify_script_detailed(command, Some("/"));
            assert_eq!(result.classification, Classification::Pure, "{command}");
            assert!(result.read_only, "{command}");
        }
        for command in [
            "sed -i '1s/foo/bar/' /testbed/adapter.go",
            "mkdir -p /testbed/new",
            "cat > /tmp/x.go <<'EOF'\npackage main\nEOF",
            "rm -rf /testbed/target",
        ] {
            let result = classifier.classify_script_detailed(command, Some("/"));
            assert_eq!(result.classification, Classification::Pure, "{command}");
            assert!(!result.read_only, "{command}");
        }
    }

    #[test]
    fn routes_guest_virtual_filesystems_to_the_guest() {
        for command in [
            "cat /proc/meminfo",
            "ls /sys/bus/nd/devices",
            "cat /agentenv/envd",
            "echo hi > /run/x",
            "mount | grep daxfs",
        ] {
            assert_ne!(classify(command), Classification::Pure, "{command}");
        }
    }

    #[test]
    fn rejects_program_execution_and_shell_state() {
        for command in [
            "cd /testbed && go build ./...",
            "cd /testbed && git diff pkg/adapter/adapter.go",
            "cat $(find /testbed -name go.mod)",
            "echo $HOME",
            "python3 /tmp/check.py",
            "export FOO=bar",
        ] {
            assert_ne!(classify(command), Classification::Pure, "{command}");
        }
    }

    #[test]
    fn relative_paths_require_known_cwd() {
        let classifier = Classifier::new("/");
        assert_eq!(
            classifier.classify_script("cat go.mod", None),
            Classification::NonPure("outside_workspace")
        );
        assert_eq!(
            classifier.classify_script("cd /testbed && cat go.mod", None),
            Classification::Pure
        );
    }
}
