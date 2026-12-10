#!/usr/bin/env bash
set -euo pipefail

# Generic installer for personal multi-skill repository.
# Auto-discovers skills under `skills/<name>/SKILL.md` and exposes executable
# scripts under `skills/<name>/scripts/` into `~/.local/bin/`.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SKILLS_ROOT="${SCRIPT_DIR}/skills"
BIN_DIR="${HOME}/.local/bin"

ACTION="install"
DRY_RUN=0
FORCE=0
REQUESTED_SKILLS=()

usage() {
  cat <<'USAGE'
Usage: ./install.sh [options] [skill-name ...]

Install or uninstall skills from ./skills/<name>/ into detected agent skill
directories and expose executable scripts in ./skills/<name>/scripts/ to
~/.local/bin/.

Options:
  --list        List available skills and exposed CLI commands
  --uninstall   Remove only symlinks created by this repository
  --dry-run     Print actions without modifying the filesystem
  --force       Replace foreign symlinks during install
  -h, --help    Show this help

Examples:
  ./install.sh                       # Install all skills
  ./install.sh orch-manager          # Install only orch-manager
  ./install.sh --dry-run             # Preview changes
  ./install.sh --uninstall           # Uninstall all skills from this repo
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall) ACTION="uninstall" ;;
    --list)      ACTION="list" ;;
    --dry-run)   DRY_RUN=1 ;;
    --force)     FORCE=1 ;;
    -h|--help)   usage; exit 0 ;;
    -*)          echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    *)           REQUESTED_SKILLS+=("$1") ;;
  esac
  shift
done

discover_all_skills() {
  local dir
  [[ -d "$SKILLS_ROOT" ]] || return 0
  for dir in "${SKILLS_ROOT}"/*; do
    if [[ -d "$dir" && -f "${dir}/SKILL.md" ]]; then
      basename "$dir"
    fi
  done | sort
}

discover_skill_bins() {
  local skill_dir="$1"
  local scripts_dir="${skill_dir}/scripts"
  [[ -d "$scripts_dir" ]] || return 0
  local f base
  for f in "${scripts_dir}"/*; do
    [[ -f "$f" && -x "$f" ]] || continue
    base="$(basename "$f")"
    case "$base" in
      _*|.*|test_*) continue ;;
    esac
    printf '%s\n' "$f"
  done | sort
}

bin_name_for_script() {
  local base
  base="$(basename "$1")"
  case "$base" in
    *.py) printf '%s\n' "${base%.py}" ;;
    *.sh) printf '%s\n' "${base%.sh}" ;;
    *)    printf '%s\n' "$base" ;;
  esac
}

run_or_echo() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

link_item() {
  local target="$1"
  local link_path="$2"
  local parent
  parent="$(dirname "$link_path")"

  if [[ -e "$link_path" && ! -L "$link_path" ]]; then
    echo "[skip] ${link_path} exists and is not a symlink" >&2
    return 0
  fi

  if [[ -L "$link_path" && "$FORCE" -eq 0 ]]; then
    local existing
    existing="$(readlink "$link_path")"
    if [[ "$existing" != "$target" && "$existing" != "${SKILLS_ROOT}/"* ]]; then
      echo "[skip] ${link_path} points outside this repository (${existing}); use --force to replace" >&2
      return 0
    fi
  fi

  run_or_echo mkdir -p "$parent"
  run_or_echo ln -sfn "$target" "$link_path"
  echo "[ok] ${link_path} -> ${target}"
}

# Build target skill list
TARGET_SKILLS=()
if [[ ${#REQUESTED_SKILLS[@]} -eq 0 ]]; then
  while IFS= read -r s; do
    [[ -n "$s" ]] && TARGET_SKILLS+=("$s")
  done < <(discover_all_skills)
else
  for s in "${REQUESTED_SKILLS[@]}"; do
    while [[ "$s" == ./* ]]; do s="${s#./}"; done
    if [[ "$s" == skills/* ]]; then s="${s#skills/}"; fi
    while [[ "$s" == */ ]]; do s="${s%/}"; done
    if [[ -z "$s" || "$s" == "." || "$s" == ".." || "$s" == */* ]]; then
      echo "Error: invalid skill name '${s}'" >&2
      exit 2
    fi
    if [[ "$ACTION" != "uninstall" && ! -f "${SKILLS_ROOT}/${s}/SKILL.md" ]]; then
      echo "Error: skill '${s}' not found under ${SKILLS_ROOT}" >&2
      exit 1
    fi
    TARGET_SKILLS+=("$s")
  done
fi

if [[ ${#TARGET_SKILLS[@]} -eq 0 && "$ACTION" != "uninstall" ]]; then
  echo "No skills found under ${SKILLS_ROOT}" >&2
  exit 0
fi

if [[ "$ACTION" == "list" ]]; then
  for s in "${TARGET_SKILLS[@]}"; do
    bins=()
    while IFS= read -r script_path; do
      [[ -n "$script_path" ]] && bins+=("$(bin_name_for_script "$script_path")")
    done < <(discover_skill_bins "${SKILLS_ROOT}/${s}")
    if [[ ${#bins[@]} -gt 0 ]]; then
      printf '%-20s cli: %s\n' "$s" "${bins[*]}"
    else
      printf '%-20s cli: (none)\n' "$s"
    fi
  done
  exit 0
fi

# Target global skill directories: always ~/.agents/skills, plus detected agents.
SKILL_BASE_DIRS=("${HOME}/.agents/skills")
for agent_dir in "${HOME}/.copilot" "${HOME}/.codex" "${HOME}/.claude" "${HOME}/.cursor"; do
  if [[ -d "$agent_dir" ]]; then
    SKILL_BASE_DIRS+=("${agent_dir}/skills")
  fi
done

owned_for_uninstall() {
  local actual="$1"
  [[ "$actual" == "${SKILLS_ROOT}/"* ]] || return 1
  if [[ ${#REQUESTED_SKILLS[@]} -eq 0 ]]; then return 0; fi
  local name root
  for name in "${TARGET_SKILLS[@]}"; do
    root="${SKILLS_ROOT}/${name}"
    if [[ "$actual" == "$root" || "$actual" == "${root}/"* ]]; then return 0; fi
  done
  return 1
}

if [[ "$ACTION" == "uninstall" ]]; then
  for base_dir in "${SKILL_BASE_DIRS[@]}" "$BIN_DIR"; do
    [[ -d "$base_dir" ]] || continue
    for link_path in "$base_dir"/*; do
      [[ -L "$link_path" ]] || continue
      actual="$(readlink "$link_path")"
      if owned_for_uninstall "$actual"; then
        run_or_echo rm -f "$link_path"
        echo "[removed] ${link_path}"
      fi
    done
  done
  exit 0
fi

# The flat binary directory cannot represent two selected scripts with one name.
declare -A BIN_OWNERS=()
for s in "${TARGET_SKILLS[@]}"; do
  while IFS= read -r script_path; do
    [[ -n "$script_path" ]] || continue
    bin_name="$(bin_name_for_script "$script_path")"
    if [[ -n "${BIN_OWNERS[$bin_name]:-}" && "${BIN_OWNERS[$bin_name]}" != "$script_path" ]]; then
      echo "Error: duplicate CLI '${bin_name}' from ${BIN_OWNERS[$bin_name]} and ${script_path}" >&2
      exit 1
    fi
    BIN_OWNERS[$bin_name]="$script_path"
  done < <(discover_skill_bins "${SKILLS_ROOT}/${s}")
done

for s in "${TARGET_SKILLS[@]}"; do
  skill_src="${SKILLS_ROOT}/${s}"
  for base_dir in "${SKILL_BASE_DIRS[@]}"; do
    link_item "$skill_src" "${base_dir}/${s}"
  done
  while IFS= read -r script_path; do
    [[ -n "$script_path" ]] || continue
    bin_name="$(bin_name_for_script "$script_path")"
    link_item "$script_path" "${BIN_DIR}/${bin_name}"
  done < <(discover_skill_bins "$skill_src")
done

if [[ "$ACTION" == "install" && ":$PATH:" != *":${BIN_DIR}:"* ]]; then
  echo "[note] Add ${BIN_DIR} to your PATH to invoke installed CLI helpers directly."
fi
