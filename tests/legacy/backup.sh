#!/usr/bin/env bash
# @describe Run restic backups for this host (@@host@@).
#   Commands that need the restic password (run, push, full, snapshots,
#   probe, status) first try to refresh it implicitly as `prime` does, but
#   only when gpg-agent already has the key cached; this never prompts.
#   Host-specific settings are sourced from ~/.config/backup/<host> if present
#   (RESTIC_REPOSITORY, RESTIC_PASSWORD_COMMAND, BACKUP_PASS_ENTRY, ...).
#   `local` and `push` write a timestamped log to ~/.cache/backup/.
#   If the `messnet` and `jq` commands are installed, what happens is also
#   reported as restic.* events (see "messnet events" below).
# @flag -q --quiet  Suppress local/push/full output unless something fails (for cron)

set -uo pipefail

PATH=$HOME/.local/share/mise/shims:$PATH:$HOME/.local/bin

# Keep a handle on the real stdout/stderr so a --quiet failure summary can
# still reach the terminal (or cron's mail) after output has been
# redirected into the log file.
exec 3>&1 4>&2

host="$(hostname -s)"
config_file="$HOME/.config/backup/$host"
cache_dir="$HOME/.cache/backup"
state_file="$cache_dir/state"
marker_file="$cache_dir/laststatus"
password_expiry_file="$cache_dir/password-expiry"
log_file=""

remote_host="user@backup.example.org"
remote_repo="sftp:$remote_host:/backups/restic"

# Under cron there is no login shell, hence no ssh-agent environment, so
# restic's default `ssh` fails with "Permission denied (publickey)". Have
# restic run cron-ssh instead, which locates a working key by itself.
remote_opts=(
    -o "sftp.command=$HOME/scripts/cron-ssh -o ServerAliveInterval=60 -o ServerAliveCountMax=240 $remote_host -s sftp"
)

keep_policy=(
    --keep-last 2
    --keep-daily 7
    --keep-weekly 8
    --keep-monthly 12
    --keep-yearly 10
)

# ---- internal helpers (not exposed as subcommands) ------------------------

_quiet() { [ "${argc_quiet:-0}" -eq 1 ]; }

# Returns non-zero (without exiting) if RESTIC_REPOSITORY is still unset
# after sourcing the config file, so `status` can degrade gracefully.
#
# Also sets (but does not export) $remote_password_command: the command
# that produces the remote repository's password. `restic copy` needs a
# password for BOTH repositories involved (the local one via -r/--password-
# command when running `local`, but via --from-repo/--from-password-command
# when running `push`); if the remote repo's password is never resolved
# explicitly, restic falls back to prompting on stdin, which under cron
# (no tty) reads as an empty password and dies with "an empty password is
# not allowed by default".
_load_config() {
    if [ -f "$config_file" ]; then
        set -a
        # shellcheck source=/dev/null
        source "$config_file"
        set +a
    fi
    : "${RESTIC_PASSWORD_COMMAND:=$HOME/scripts/restic-password-command}"
    export RESTIC_PASSWORD_COMMAND
    [ "${BACKUP_MESSNET:-1}" = 0 ] && events_on=0
    # Optional hint for cron-ssh: which ssh key (fingerprint, path or
    # comment) to use for the remote repo, to avoid trying every key.
    [ -n "${BACKUP_SSH_KEY_DESCRIPTION:-}" ] &&
        export CRON_SSH_KEY_DESCRIPTION="$BACKUP_SSH_KEY_DESCRIPTION"
    if [ -n "${BACKUP_REMOTE_PASS_ENTRY:-}" ]; then
        remote_password_command="$HOME/scripts/restic-password-command remote"
    else
        remote_password_command="$RESTIC_PASSWORD_COMMAND"
    fi
    [ -n "${RESTIC_REPOSITORY:-}" ]
}

_require_config() {
    _load_config || {
        echo "RESTIC_REPOSITORY must be set in $config_file" >&2
        exit 1
    }
}

_log_setup() {
    mkdir -p "$cache_dir"
    log_file="$cache_dir/$(date +%Y%m%d-%H%M%S).log"
    if _quiet; then
        exec >>"$log_file" 2>&1
    else
        exec > >(tee -a "$log_file") 2> >(tee -a "$log_file" >&2)
    fi
    log "logging to $log_file"
}

log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

# Drop a one-word ok/fail marker (mtime doubling as "when"), so a prompt
# or other lightweight monitor can learn backup health without parsing
# logs or the state file. Written after local/push/full -- not prime or
# probe, neither of which reflects a real backup outcome.
_write_marker() {
    local rc="$1" word
    word=ok; [ "$rc" -eq 0 ] || word=fail
    mkdir -p "$cache_dir"
    printf '%s' "$word" > "$marker_file"
}

# If running --quiet, a failure otherwise produces no cron-visible output at
# all, so dump a short summary (grepped for '^error' lines) to the real
# stderr (fd 4, saved before _log_setup redirected the current one).
_maybe_report_failure() {
    local rc="$1"
    _write_marker "$rc"
    if [ "$rc" -ne 0 ] && _quiet; then
        {
            echo "backup: FAILED (log: $log_file)"
            grep -iE '^(error|fatal)' "$log_file" | sort | uniq -c || tail -n 20 "$log_file"
        } >&4
    fi
    return "$rc"
}

# apt install lockfile-progs
_lock() {
    if lockfile-create --retry 0 "$BASH_SOURCE" ; then
        trap 'lockfile-remove "$BASH_SOURCE"' EXIT
        log "grabbed lock"
    else
        log "another backup is already running; exiting"
        _quiet && echo "backup: another backup is already running; exiting" >&4
        exit 1
    fi
}

_record_state() {
    local phase="$1" rc="$2" result
    result=ok; [ "$rc" -eq 0 ] || result=fail
    mkdir -p "$cache_dir"
    printf '%s %s %s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$phase" "$result" "$log_file" >> "$state_file"
}

# ---- messnet events (optional) --------------------------------------------
#
# When the `messnet` and `jq` commands are installed, report what happens as
# events (schemas: messnet's src/messnet/schemas/restic.*.json, described in
# its docs/events.org):
#
#   restic.commit.v1  one backup or copy attempt, ok or not, with restic's own
#                     statistics.  Subject names the stream: run (the main
#                     backup), run/NAME (an extra tree) or push (the copy to
#                     the remote repository).
#   restic.forget.v1  retention (`forget --prune`) before a backup.
#   restic.prime.v1   the password cache was primed (subject: local).
#   restic.status.v1  roll-up of the latest commits and forgets, plus whether
#                     the password cache is primed (subject: backup).
#
# Reporting never changes what the backup does or how the script exits: an
# emit that fails is logged and ignored.  BACKUP_MESSNET=0 in the config file
# turns it off.

events_on=0
command -v messnet >/dev/null 2>&1 && command -v jq >/dev/null 2>&1 && events_on=1
restic_out=""   # copy of the last _run_restic output, kept for reporting

_now() { date -Iseconds; }
_epoch() { date +%s.%N; }
_elapsed() { LC_ALL=C awk -v a="$1" -v b="$2" 'BEGIN { printf "%.3f", b - a }'; }

# A repository name without any password (rest:https://u:pw@h/ -> rest:https://u@h/).
_repo_public() { sed -E 's#(://[^/@:]*):[^/@]*@#\1@#' <<<"$1"; }

# local: a path on this host; remote: any restic backend with a scheme
# (sftp:, rest:, s3:, ...).
_repo_location() {
    if [[ "$1" =~ ^[A-Za-z][A-Za-z0-9+.-]*: ]] && [[ "$1" != local:* ]]; then
        echo remote
    else
        echo local
    fi
}

# What went wrong, from restic's output FILE: its error/fatal lines, else
# its last line.
_restic_error_text() {
    local text
    text=$(grep -iE '^(error|fatal)' "$1" | sort -u | head -n 3 | awk 'NR > 1 { printf "; " } { printf "%s", $0 }')
    [ -n "$text" ] || text=$(grep -v '^[[:space:]]*$' "$1" | tail -n 1)
    echo "${text:-restic exited with status $2}"
}

# _emit TYPE SUBJECT JSON: send one event; failures are logged, never fatal.
_emit() {
    [ "$events_on" -eq 1 ] || return 0
    if [ -z "$3" ]; then
        log "no data for $1 event; not reported"
        return 0
    fi
    printf '%s\n' "$3" | timeout 60 messnet emit "$1" -P backup -s "$2" -d - ||
        log "messnet emit $1 ($2) failed; continuing"
    return 0
}

# _emit_obj TYPE SUBJECT JQ-PROGRAM [JQ-ARGS...]: emit the object JQ-PROGRAM builds.
_emit_obj() {
    [ "$events_on" -eq 1 ] || return 0
    local type="$1" subject="$2" prog="$3" data
    shift 3
    data=$(jq -n -c "$@" "$prog") || data=""
    _emit "$type" "$subject" "$data"
}

# Seconds from a /proc/keys timeout column ("3d", "12h", "45m", "30", "perm",
# "expd"); fails if there is no meaningful countdown.
_timeout_seconds() {
    local raw="$1" num unit
    case "$raw" in
        perm|"") return 1 ;;
        expd) echo 0; return 0 ;;
    esac
    num="${raw%[a-zA-Z]}"
    unit="${raw##*[0-9]}"
    case "$unit" in
        w) echo $(( num * 604800 )) ;;
        d) echo $(( num * 86400 )) ;;
        h) echo $(( num * 3600 )) ;;
        m) echo $(( num * 60 )) ;;
        s|"") echo "$num" ;;
        *) return 1 ;;
    esac
}

# _key_json KEY-DESCRIPTION [EXPIRY-FILE]: the cached password's state as a
# JSON object.  EXPIRY-FILE (an epoch time, written by `prime`) gives an exact
# expiry; without it the kernel's coarse countdown is used.
_key_json() {
    local desc="$1" expfile="${2:-}" kr kid raw secs exp now
    kr=$(keyctl get_persistent @s 2>/dev/null) || {
        echo '{"primed":false,"error":"persistent keyring unavailable"}'
        return
    }
    kid=$(keyctl search "$kr" user "$desc" 2>/dev/null) || {
        echo '{"primed":false}'
        return
    }
    now=$(date +%s)
    if [ -n "$expfile" ] && exp=$(cat "$expfile" 2>/dev/null) && [ "$exp" -gt "$now" ] 2>/dev/null; then
        jq -n -c --argjson s "$(( exp - now ))" --arg e "$(date -d "@$exp" -Iseconds)" \
            '{primed: true, ttl_remaining: $s, expires: $e}'
        return
    fi
    raw=$(awk -v id="$(printf '%08x' "$kid")" '$1==id{print $4}' /proc/keys)
    if secs=$(_timeout_seconds "$raw" 2>/dev/null); then
        jq -n -c --argjson s "$secs" '{primed: true, ttl_remaining: $s}'
    else
        echo '{"primed":true}'
    fi
}

_prime_json() {
    local json
    json=$(jq -n -c --argjson l "$(_key_json restic-backup-password "$(_expiry_file local)")" '{local: $l}')
    if [ -n "${BACKUP_REMOTE_PASS_ENTRY:-}" ]; then
        json=$(jq -c --argjson r "$(_key_json restic-backup-password-remote "$(_expiry_file remote)")" '. + {remote: $r}' <<<"$json")
    fi
    echo "$json"
}

# Emit restic.status.v1: the newest commit and forget event of every stream
# (messnet keeps exactly that as its "state"), plus the password cache.
_emit_status() {
    [ "$events_on" -eq 1 ] || return 0
    local node events data
    node=$(messnet config show 2>/dev/null | jq -r '.node // empty')
    if [ -z "$node" ]; then
        log "cannot tell the messnet node name; status not reported"
        return 0
    fi
    messnet state update >/dev/null 2>&1
    events=$(messnet state get 'restic.*' -o "$node" --format json 2>/dev/null) || {
        log "cannot read messnet state; status not reported"
        return 0
    }
    data=$(jq -s -c --argjson prime "$(_prime_json)" '
        def outcome: {result: .data.result, time: .time}
            + ((.data // {}) | with_entries(select(.key | IN("method", "location", "repository",
                "snapshot_id", "snapshots_copied", "snapshots_removed", "total_files_processed",
                "total_bytes_processed", "data_added", "duration", "exit_code", "error"))));
        def stream($t): map(select(.type == $t and .subject != null) | {key: .subject, value: outcome}) | from_entries;
        stream("restic.commit.v1") as $commits
        | stream("restic.forget.v1") as $forget
        | ([$commits[], $forget[]] | map(.result)) as $r
        | {result: (if ($r | length) == 0 then "unknown"
                    elif any($r[]; . == "fail") then "fail"
                    elif any($r[]; . == "partial") then "partial"
                    else "ok" end),
           commits: $commits, prime: $prime}
          + (if ($forget | length) > 0 then {forget: $forget} else {} end)
    ' <<<"$events") || data=""
    _emit restic.status.v1 backup "$data"
}

# Restic's `backup --json` output FILE (stdout and stderr together: errors
# arrive on stderr), as the text restic itself would print.  Lines that are not
# JSON are passed through.
_show_backup() {
    jq -R -n -r '
        [inputs | . as $l | try fromjson catch $l] as $m
        | ($m[] | strings),
          ($m | map(objects | select(.message_type == "error") | "error: \(.error.message)") | unique[]),
          ($m[] | objects | select(.message_type == "summary")
            | "Files:       \(.files_new) new, \(.files_changed) changed, \(.files_unmodified) unmodified",
              "Dirs:        \(.dirs_new) new, \(.dirs_changed) changed, \(.dirs_unmodified) unmodified",
              "Added to the repository: \(.data_added) bytes (\(.data_added_packed) stored)",
              "processed \(.total_files_processed) files, \(.total_bytes_processed) bytes in \((.total_duration * 100 | round) / 100)s",
              "snapshot \(.snapshot_id[:8]) saved"),
          ($m[] | objects | select(.message_type == "exit_error") | .message | rtrimstr("\n"))
    ' "$1"
}

# _commit_backup_json RC OUT PATH START END SECONDS: the restic.commit.v1 data
# for a `restic backup --json` run whose stdout and stderr are in OUT.
_commit_backup_json() {
    local rc="$1" out="$2" path="$3" start="$4" end="$5" secs="$6" repo
    repo=$(_repo_public "$RESTIC_REPOSITORY")
    jq -R -n -c \
        --argjson rc "$rc" --arg repo "$repo" --arg loc "$(_repo_location "$repo")" \
        --arg path "$path" --arg start "$start" --arg end "$end" --argjson secs "$secs" \
        --arg ver "$(restic version 2>/dev/null | awk '{ print $2; exit }')" \
        --arg errtxt "$(_restic_error_text "$out" "$rc")" '
        [inputs | fromjson? | objects] as $m
        | ($m | map(select(.message_type == "summary")) | last // {}) as $s
        | ($m | map(select(.message_type == "error"))) as $errs
        | ($m | map(select(.message_type == "exit_error")) | last // {}) as $x
        | ([$x.message // empty | rtrimstr("\n") | gsub("\n"; " ")] + ($errs | map(.error.message) | unique | .[:3])) as $why
        | {result: (if $rc == 0 then "ok" elif $rc == 3 then "partial" else "fail" end),
           method: "backup", repository: $repo, location: $loc, paths: [$path],
           exit_code: $rc,
           started: ($s.backup_start // $start), ended: ($s.backup_end // $end),
           duration: ($s.total_duration // $secs)}
          + (if $ver != "" then {restic_version: $ver} else {} end)
          + ($s | with_entries(select(.key | IN("snapshot_id", "files_new", "files_changed",
                "files_unmodified", "dirs_new", "dirs_changed", "dirs_unmodified", "data_blobs",
                "tree_blobs", "data_added", "data_added_packed", "total_files_processed",
                "total_bytes_processed"))))
          + (if $rc != 0 then {error: ((if ($why | length) > 0 then ($why | join("; ")) else $errtxt end) | .[:1000])} else {} end)
          + (if ($errs | length) > 0 then {error_count: ($errs | map(.item) | unique | length)} else {} end)
    ' "$out"
}

# _commit_copy_json RC START END SECONDS: the restic.commit.v1 data for a
# `restic copy` run whose output is in $restic_out.
_commit_copy_json() {
    local rc="$1" start="$2" end="$3" secs="$4" repo src snaps stats='{}'
    repo=$(_repo_public "$remote_repo")
    src=$(_repo_public "$RESTIC_REPOSITORY")
    # restic copy has no JSON output; each snapshot is "snapshot SRC of [...]",
    # a progress line "N / N packs copied", then "snapshot NEW saved".
    snaps=$(tr '\r' '\n' <"$restic_out" | LC_ALL=C awk '
        /^snapshot [0-9a-f]+ of \[/ { src = $2 }
        /[0-9]+ \/ [0-9]+ packs copied/ { if (match($0, /[0-9]+ \/ [0-9]+ packs copied/)) { split(substr($0, RSTART, RLENGTH), a, " "); packs = a[3] } }
        /^snapshot [0-9a-f]+ saved/ { printf "%s\t%s\t%s\n", $2, src, packs; src = ""; packs = "" }
    ' | jq -R -n -c '[inputs | split("\t")
        | {id: .[0]} + (if .[1] != "" then {source_id: .[1]} else {} end)
                     + (if .[2] != "" then {packs: (.[2] | tonumber)} else {} end)]')
    # Files and bytes of the snapshots copied, from their summaries in the
    # source repository (best effort).
    if [ "$rc" -eq 0 ] && [ "$(jq 'length' <<<"$snaps")" -gt 0 ]; then
        stats=$(timeout 120 restic snapshots --json 2>/dev/null | jq -c --argjson snaps "$snaps" '
            ($snaps | map(.source_id // empty)) as $ids
            | map(select(.short_id as $i | $ids | index($i)) | .summary // empty)
            | if length == 0 then {} else
                {total_files_processed: (map(.total_files_processed) | add),
                 total_bytes_processed: (map(.total_bytes_processed) | add)} end' 2>/dev/null)
        [ -n "$stats" ] || stats='{}'
    fi
    jq -n -c \
        --argjson rc "$rc" --arg repo "$repo" --arg loc "$(_repo_location "$repo")" --arg src "$src" \
        --arg start "$start" --arg end "$end" --argjson secs "$secs" \
        --argjson snaps "$snaps" --argjson stats "$stats" \
        --arg ver "$(restic version 2>/dev/null | awk '{ print $2; exit }')" \
        --arg errtxt "$(_restic_error_text "$restic_out" "$rc")" '
        {result: (if $rc == 0 then "ok" else "fail" end),
         method: "copy", repository: $repo, location: $loc, source_repository: $src,
         snapshots_copied: ($snaps | length), snapshots: $snaps,
         exit_code: $rc, started: $start, ended: $end, duration: $secs}
        + (if $ver != "" then {restic_version: $ver} else {} end)
        + $stats
        + (if $rc != 0 then {error: ($errtxt | .[:1000])} else {} end)'
}

# _forget_json RC START END SECONDS: the restic.forget.v1 data for a
# `forget --prune` run whose output is in $restic_out.
_forget_json() {
    local rc="$1" start="$2" end="$3" secs="$4" repo kept removed policy
    repo=$(_repo_public "$RESTIC_REPOSITORY")
    kept=$(awk '/^keep [0-9]+ snapshots?:/ { n += $2 } END { print n + 0 }' "$restic_out")
    removed=$(awk '/^remove [0-9]+ snapshots?:/ { n += $2 } END { print n + 0 }' "$restic_out")
    # keep_policy holds option/value pairs: --keep-last 2 --keep-daily 7 ...
    policy=$(jq -n -c --arg pairs "${keep_policy[*]}" '[$pairs | split(" ") | _nwise(2)
        | {key: (.[0] | ltrimstr("--keep-")), value: (.[1] | tonumber)}] | from_entries')
    jq -n -c \
        --argjson rc "$rc" --arg repo "$repo" --arg loc "$(_repo_location "$repo")" \
        --arg start "$start" --arg end "$end" --argjson secs "$secs" \
        --argjson kept "$kept" --argjson removed "$removed" --argjson policy "$policy" \
        --arg ver "$(restic version 2>/dev/null | awk '{ print $2; exit }')" \
        --arg errtxt "$(_restic_error_text "$restic_out" "$rc")" '
        {result: (if $rc == 0 then "ok" else "fail" end),
         repository: $repo, location: $loc, prune: true, keep_policy: $policy,
         exit_code: $rc, started: $start, ended: $end, duration: $secs}
        + (if $ver != "" then {restic_version: $ver} else {} end)
        + (if $rc == 0 then {snapshots_kept: $kept, snapshots_removed: $removed} else {error: ($errtxt | .[:1000])} end)'
}

# ---- restic runners ---------------------------------------------------------

# Run restic, showing its output in the log while keeping a copy in
# $restic_out (the caller removes it) so the outcome can be reported.
_run_restic() {
    log "+ restic $*"
    restic_out=$(mktemp)
    restic "$@" 2>&1 | tee "$restic_out"
    return "${PIPESTATUS[0]}"
}

# Prune old snapshots, reporting restic.forget.v1 (subject: run).
_run_forget() {
    local rc start t0
    start=$(_now) t0=$(_epoch)
    _run_restic forget --prune "${keep_policy[@]}"
    rc=$?
    if [ "$events_on" -eq 1 ]; then
        _emit restic.forget.v1 run "$(_forget_json "$rc" "$start" "$(_now)" "$(_elapsed "$t0" "$(_epoch)")")"
    fi
    rm -f "$restic_out"
    return "$rc"
}

# _run_backup SUBJECT PATH [RESTIC-OPTIONS...]: `restic backup PATH`, logged as
# restic's usual text, reported as restic.commit.v1 with the given SUBJECT.
# restic runs with --json to get its statistics, so its output reaches the
# log when it finishes rather than as it goes.
_run_backup() {
    local subject="$1" path="$2" out rc start t0
    shift 2
    out=$(mktemp)
    log "+ restic backup $* $path"
    start=$(_now) t0=$(_epoch)
    restic backup --json "$@" "$path" >"$out" 2>&1
    rc=$?
    _show_backup "$out"
    if [ "$events_on" -eq 1 ]; then
        _emit restic.commit.v1 "$subject" \
            "$(_commit_backup_json "$rc" "$out" "$path" "$start" "$(_now)" "$(_elapsed "$t0" "$(_epoch)")")"
    fi
    rm -f "$out"
    return "$rc"
}

_do_local() {
    local rc=0 one
    _run_forget || rc=1
    _run_backup run "$HOME" \
        --one-file-system \
        --exclude-caches \
        --exclude-file "$HOME/.config/restic/exclude.txt" \
        --exclude-file "$HOME/.config/restic/exclude-home.txt" || rc=1

    # One lucky host also backs up the syncthing trees.
    if [ "$host" = "syncthing-host" ]; then
        for one in "$HOME/sync" "$HOME/org" /srv/syncthing/*; do
            [ -e "$one" ] || continue
            _run_backup "run/$(basename "$one")" "$one" --quiet \
                --exclude-file "$HOME/.config/restic/exclude.txt" || rc=1
        done
    fi

    [ "$rc" -eq 0 ] && log "local backup succeeded" || log "local backup FAILED"
    _record_state local "$rc"
    return "$rc"
}

_do_push() {
    local rc=0 restic_rc start t0 local_password_command="$RESTIC_PASSWORD_COMMAND"
    start=$(_now) t0=$(_epoch)
    # The remote repo is -r here, so it needs RESTIC_PASSWORD_COMMAND; the
    # local repo is --from-repo, so it needs RESTIC_FROM_PASSWORD_COMMAND.
    # Both are set explicitly (rather than left to ambient env vars) so
    # this works the same under cron as it does interactively.  (The local
    # command is saved first: assignments in a prefix list take effect left
    # to right, so "$RESTIC_PASSWORD_COMMAND" would already be the remote one.)
    RESTIC_PASSWORD_COMMAND="$remote_password_command" \
        RESTIC_FROM_PASSWORD_COMMAND="$local_password_command" \
        _run_restic -r "$remote_repo" "${remote_opts[@]}" copy --from-repo "$RESTIC_REPOSITORY"
    restic_rc=$?
    [ "$restic_rc" -eq 0 ] || rc=1
    if [ "$events_on" -eq 1 ]; then
        _emit restic.commit.v1 push \
            "$(_commit_copy_json "$restic_rc" "$start" "$(_now)" "$(_elapsed "$t0" "$(_epoch)")")"
    fi
    rm -f "$restic_out"
    [ "$rc" -eq 0 ] && log "push succeeded" || log "push FAILED"
    _record_state push "$rc"
    return "$rc"
}

_since() {
    local then diff now
    now=$(date +%s)
    then=$(date -d "$1" +%s 2>/dev/null) || { echo "unknown"; return; }
    diff=$(( now - then ))
    if [ "$diff" -lt 60 ]; then echo "${diff}s ago"
    elif [ "$diff" -lt 3600 ]; then echo "$(( diff / 60 ))m ago"
    elif [ "$diff" -lt 86400 ]; then echo "$(( diff / 3600 ))h ago"
    else echo "$(( diff / 86400 ))d ago"
    fi
}

_phase_report() {
    local phase="$1" last_attempt last_success ts result logf
    last_attempt=$(awk -v p="$phase" '$2==p{line=$0} END{print line}' "$state_file" 2>/dev/null)
    if [ -z "$last_attempt" ]; then
        echo "  $phase: never run"
        return
    fi
    ts=$(awk '{print $1}' <<<"$last_attempt")
    result=$(awk '{print $3}' <<<"$last_attempt")
    logf=$(awk '{print $4}' <<<"$last_attempt")
    if [ "$result" = ok ]; then
        echo "  $phase: ok, succeeded $(_since "$ts")"
        return
    fi
    last_success=$(awk -v p="$phase" '$2==p && $3=="ok"{line=$0} END{print line}' "$state_file" 2>/dev/null)
    if [ -n "$last_success" ]; then
        echo "  $phase: FAILED $(_since "$ts") (last success $(_since "$(awk '{print $1}' <<<"$last_success")"))"
    else
        echo "  $phase: FAILED $(_since "$ts"); no prior success recorded"
    fi
    if [ -n "$logf" ] && [ -f "$logf" ]; then
        local errors
        errors=$(grep -iE '^(error|fatal)' "$logf" | sort | uniq -c)
        if [ -n "$errors" ]; then
            echo "    errors from $logf:"
            echo "$errors" | sed 's/^/      /'
        else
            echo "    see $logf"
        fi
    else
        echo "    see $cache_dir"
    fi
}

_snapshot_status() {
    local out rc
    out=$(restic snapshots --compact --latest=1 --no-lock 2>&1)
    rc=$?
    if [ "$rc" -eq 0 ]; then
        echo "  latest snapshot:"
        echo "$out" | sed 's/^/    /'
    else
        echo "  latest snapshot: unavailable ($out)"
    fi
}

_password_status_one() {
    local key_desc="$1" label="$2" kr kid raw
    kr=$(keyctl get_persistent @s 2>/dev/null) || { echo "  $label: persistent keyring unavailable"; return; }
    kid=$(keyctl search "$kr" user "$key_desc" 2>/dev/null) || { echo "  $label: NOT PRIMED -- run 'backup prime'"; return; }
    raw=$(awk -v id="$(printf '%08x' "$kid")" '$1==id{print $4}' /proc/keys)
    echo "  $label: primed, expires in ${raw:-unknown}"
}

_password_status() {
    _password_status_one restic-backup-password "password agent (local)"
    if [ -n "${BACKUP_REMOTE_PASS_ENTRY:-}" ]; then
        _password_status_one restic-backup-password-remote "password agent (remote)"
    fi
}

_probe_result() {
    local name="$1" status="$2" detail="${3:-}"
    case "$status" in
        ok)   printf '  [OK]   %s%s\n' "$name" "${detail:+ -- $detail}" ;;
        fail) printf '  [FAIL] %s%s\n' "$name" "${detail:+ -- $detail}" ;;
    esac
}

# Check that the password agent (kernel keyring) is primed, without
# printing the password itself.
_probe_password_agent_one() {
    local key_desc="$1" label="$2" kr kid raw
    kr=$(keyctl get_persistent @s 2>/dev/null) || {
        _probe_result "$label" fail "persistent keyring unavailable"
        return 1
    }
    kid=$(keyctl search "$kr" user "$key_desc" 2>/dev/null) || {
        _probe_result "$label" fail "not primed -- run 'backup prime'"
        return 1
    }
    raw=$(awk -v id="$(printf '%08x' "$kid")" '$1==id{print $4}' /proc/keys)
    _probe_result "$label" ok "primed, expires in ${raw:-unknown}"
}

_probe_password_agent() {
    local rc=0
    _probe_password_agent_one restic-backup-password "password agent (local)" || rc=1
    if [ -n "${BACKUP_REMOTE_PASS_ENTRY:-}" ]; then
        _probe_password_agent_one restic-backup-password-remote "password agent (remote)" || rc=1
    fi
    return "$rc"
}

# Run a password command (via `sh -c`, same as restic itself does) and
# confirm it produces a non-empty password, without ever printing the
# password itself. This only proves the command runs -- it does NOT prove
# the password is correct for any given repo; _probe_repo_auth checks that
# separately.
_probe_password_command_one() {
    local cmd="$1" label="$2" pw rc err
    pw=$(sh -c "$cmd" 2>/dev/null)
    rc=$?
    if [ "$rc" -ne 0 ]; then
        err=$(sh -c "$cmd" 2>&1 >/dev/null)
        _probe_result "$label ($cmd)" fail "exited $rc: $err"
        return 1
    fi
    if [ -z "$pw" ]; then
        _probe_result "$label ($cmd)" fail "produced an empty password"
        return 1
    fi
    _probe_result "$label ($cmd)" ok "returned ${#pw} characters"
}

_probe_password_command() {
    local rc=0
    _probe_password_command_one "$RESTIC_PASSWORD_COMMAND" "password command (local)" || rc=1
    if [ "$remote_password_command" != "$RESTIC_PASSWORD_COMMAND" ]; then
        _probe_password_command_one "$remote_password_command" "password command (remote)" || rc=1
    fi
    return "$rc"
}

# Check that this script's own run-lock is currently free (a stuck lock
# from a crashed run would make `full` bail out immediately).
_probe_lock() {
    if lockfile-create --retry 0 "$BASH_SOURCE" 2>/dev/null; then
        lockfile-remove "$BASH_SOURCE"
        _probe_result "run lock" ok
        return 0
    fi
    _probe_result "run lock" fail "another backup appears to be running, or a stale lock is present"
    return 1
}

_probe_excludes() {
    local f rc=0
    for f in "$HOME/.config/restic/exclude.txt" "$HOME/.config/restic/exclude-home.txt"; do
        if [ -r "$f" ]; then
            _probe_result "exclude file $f" ok
        else
            _probe_result "exclude file $f" fail "missing or unreadable"
            rc=1
        fi
    done
    return "$rc"
}

# Verify a repo is reachable AND that RESTIC_PASSWORD_COMMAND's password
# actually opens it, without taking a real backup lock for long: `cat
# config` is the cheapest possible authenticated read. Interprets restic's
# documented exit codes (10 no repo, 11 already locked, 12 wrong password)
# so the caller doesn't have to guess what "wrong password or no key
# found" actually meant. Wrapped in `timeout` since an unreachable sftp
# host would otherwise hang rather than fail fast.
_probe_repo_auth() {
    local label="$1" repo="$2" secs="${3:-15}" out rc
    shift 3
    out=$(timeout "$secs" restic -r "$repo" "$@" cat config 2>&1 >/dev/null)
    rc=$?
    case "$rc" in
        0)   _probe_result "$label" ok "repository exists, password is correct" ;;
        10)  _probe_result "$label" fail "repository not found at $repo" ;;
        11)  _probe_result "$label" fail "repository is already locked (stale lock? try: restic -r $repo unlock)" ;;
        12)  _probe_result "$label" fail "wrong password -- RESTIC_PASSWORD_COMMAND's output does not open this repo" ;;
        124) _probe_result "$label" fail "timed out after ${secs}s -- host unreachable, or hung (network/sftp issue)" ;;
        *)   _probe_result "$label" fail "restic exited $rc: $(echo "$out" | tail -1)" ;;
    esac
    return "$rc"
}

# Where the exact expiry of KEY-NAME's cached password is kept (epoch seconds).
_expiry_file() {
    if [ "$1" = local ]; then echo "$password_expiry_file"; else echo "$password_expiry_file-remote"; fi
}

# _prime_fail KEY-NAME MESSAGE [EVENT-MESSAGE]: say that priming failed, also as
# a restic.prime.v1 event.  The event's message must not name the password
# entry.  Always returns 1.
_prime_fail() {
    [ "${prime_implicit:-0}" -eq 1 ] && return 1
    echo "$2" >&2
    _emit_obj restic.prime.v1 "$1" '{result: "fail", error: $e}' --arg e "${3:-$2}"
    return 1
}

# `pass` ENTRY.  In implicit mode (see _auto_prime) gpg is told never to ask
# for a passphrase (--pinentry-mode error: it fails at once if the key is not
# already cached in gpg-agent, instead of running pinentry/askpass), stdin is
# detached, and a timeout is a last-resort guard, so an unattended call can't
# hang.
_pass() {
    if [ "${prime_implicit:-0}" -eq 1 ]; then
        PASSWORD_STORE_GPG_OPTS="${PASSWORD_STORE_GPG_OPTS:-} --pinentry-mode error" \
            timeout 30 pass "$1" </dev/null 2>/dev/null
    else
        pass "$1"
    fi
}

# Prime a single keyring entry from a `pass` entry. key_name is "local" or
# "remote" (matches restic-password-command's argument and the warn-marker
# file it maintains); key_desc is the keyring key description it stores
# under.  Reports restic.prime.v1 with key_name as its subject.
_prime_one() {
    local key_name="$1" key_desc="$2" pass_entry="$3" ttl="$4"
    local raw pw kr kid old expiry_epoch
    # `pass` entries commonly carry metadata on lines after the secret
    # (e.g. a URL or username), so only the first line is the password.
    raw=$(_pass "$pass_entry") || {
        _prime_fail "$key_name" "failed to read '$pass_entry' from pass" "failed to read the password from pass"
        return 1
    }
    pw=${raw%%$'\n'*}
    [ -n "$pw" ] || {
        _prime_fail "$key_name" "pass returned an empty password for '$pass_entry'" "pass returned an empty password"
        return 1
    }

    kr=$(keyctl get_persistent @s) || { _prime_fail "$key_name" "cannot access persistent keyring"; return 1; }
    old=$(keyctl search "$kr" user "$key_desc" 2>/dev/null) || true
    [ -n "$old" ] && keyctl unlink "$old" "$kr" >/dev/null 2>&1
    kid=$(printf '%s' "$pw" | keyctl padd user "$key_desc" "$kr")
    keyctl timeout "$kid" "$ttl"

    expiry_epoch=$(date -d "+${ttl} seconds" +%s)
    mkdir -p "$cache_dir"
    printf '%s\n' "$expiry_epoch" > "$(_expiry_file "$key_name")"
    rm -f "$cache_dir/password-warned-$key_name"
    echo "primed $key_desc; valid $(( ttl / 86400 )) day(s), until $(date -d "@$expiry_epoch" '+%Y-%m-%d %H:%M:%S')"
    _emit_obj restic.prime.v1 "$key_name" '{result: "ok", ttl: $ttl, expires: $exp}' \
        --argjson ttl "$ttl" --arg exp "$(date -d "@$expiry_epoch" -Iseconds)"
}

# Prime the local repository's password and, if BACKUP_REMOTE_PASS_ENTRY is
# set, the remote one.  Both are attempted; fails if either does.
_prime() {
    local ttl="$1" rc=0
    if [ -z "${BACKUP_PASS_ENTRY:-}" ]; then
        _prime_fail local "BACKUP_PASS_ENTRY must be set in $config_file (the 'pass' entry holding the restic password)" \
            "BACKUP_PASS_ENTRY is not set"
        return 1
    fi
    _prime_one local restic-backup-password "$BACKUP_PASS_ENTRY" "$ttl" || rc=1
    if [ -n "${BACKUP_REMOTE_PASS_ENTRY:-}" ]; then
        _prime_one remote restic-backup-password-remote "$BACKUP_REMOTE_PASS_ENTRY" "$ttl" || rc=1
    fi
    return "$rc"
}

# Implicitly refresh the cached password(s) at the start of a command that
# needs them.  This only succeeds when gpg-agent already holds the key; it
# never prompts (see _pass), so it is safe to call from cron.  Failure is
# silent and harmless: if nothing is cached the command itself will fail
# with its usual "run 'backup prime'" message.  Needs the config loaded.
_auto_prime() {
    [ -n "${BACKUP_PASS_ENTRY:-}" ] || return 0
    command -v pass >/dev/null 2>&1 || return 0
    local out
    if out=$(prime_implicit=1 _prime "${BACKUP_PRIME_TTL:-604800}"); then
        log "implicit prime: ok"
    else
        log "implicit prime: not done (pass could not decrypt without prompting)"
    fi
    return 0
}

# ---- subcommands ------------------------------------------------------

# @cmd Run the local restic backup: prune old snapshots, then back up $HOME
#   (and, on syncthing-host, the syncthing trees).
# @alias local
run() {
    _require_config
    _log_setup
    _auto_prime
    _lock
    _do_local
    local rc=$?
    _emit_status
    _maybe_report_failure "$rc"
}

# @cmd Copy the local repository to the remote repo via `restic copy`.
push() {
    _require_config
    _log_setup
    _auto_prime
    _lock
    _do_push
    local rc=$?
    _emit_status
    _maybe_report_failure "$rc"
}

# @cmd Do a `run` and a then `push`.
full() {
    _require_config
    _log_setup
    _auto_prime
    _lock
    local rc=0
    _do_local || rc=1
    _do_push || rc=1
    _emit_status
    _maybe_report_failure "$rc"
}

# @cmd Show the most recent snapshot.
snapshots() {
    _require_config
    _auto_prime
    restic snapshots --compact --latest=1
}

# @cmd Summarize backup health: time since the last successful local/push
#   run, whether the last attempt succeeded (with an error summary pulled
#   from that run's log if not), the latest restic snapshot, and whether
#   the password agent (see `prime`) is still valid.  Starts by quietly
#   trying to refresh the cached password (see `prime`).  Also refreshes the
#   restic.status.v1 messnet event, if messnet is available.
status() {
    echo "backup status for $host"
    _load_config && _auto_prime
    _phase_report local
    _phase_report push
    if _load_config; then
        _snapshot_status
    else
        echo "  latest snapshot: not configured ($config_file missing or incomplete)"
    fi
    _password_status
    _emit_status
}

# @cmd Fetch the restic password(s) via `pass` (prompts gpg-agent/pinentry
#   if needed) and cache them in the kernel persistent keyring so
#   cron-driven runs don't depend on a live gpg-agent. Primes the local
#   repo's password (BACKUP_PASS_ENTRY), and also the remote repo's
#   password (BACKUP_REMOTE_PASS_ENTRY) if that's configured. Run this
#   interactively, roughly once a week -- `restic-password-command` will
#   warn (via push-notify) as a cached copy nears expiry, and fail clearly
#   once it's gone.
# @option --ttl <seconds>  How long the cached password stays valid [default: 604800 (7 days)]
prime() {
    _require_config
    _prime "${argc_ttl:-604800}"
    local rc=$?
    _emit_status
    return "$rc"
}

# @cmd Check every gate `full` depends on -- config, primed password agent,
#   RESTIC_PASSWORD_COMMAND output, run lock, exclude files, and auth
#   against both the local and remote repos -- without running an actual
#   backup or copy. Exits non-zero if anything would block `full`.
probe() {
    local rc=0
    echo "backup probe for $host"

    if _load_config; then
        _probe_result "config ($config_file)" ok
    else
        _probe_result "config ($config_file)" fail "RESTIC_REPOSITORY not set after sourcing"
        echo "cannot continue without a valid config"
        exit 1
    fi

    _auto_prime

    _probe_password_agent || rc=1
    _probe_password_command || rc=1
    _probe_lock || rc=1
    _probe_excludes || rc=1
    _probe_repo_auth "local repo ($RESTIC_REPOSITORY)" "$RESTIC_REPOSITORY" 10 || rc=1
    RESTIC_PASSWORD_COMMAND="$remote_password_command" \
        _probe_repo_auth "remote repo ($remote_repo)" "$remote_repo" 20 "${remote_opts[@]}" || rc=1

    if [ "$rc" -eq 0 ]; then
        echo "all checks passed -- 'backup full' should get past auth/locking"
    else
        echo "one or more checks FAILED -- see above"
    fi
    exit "$rc"
}

# @cmd Print an example ~/.config/backup/<host> file to stdout, with
#   comments explaining each supported configuration variable. Redirect to
#   ~/.config/backup/$(hostname -s) and edit as needed:
#     backup config > ~/.config/backup/$(hostname -s)
config() {
    cat <<EOF
# Configuration for ~/scripts/backup on $host.
# This file is sourced as shell (via 'set -a; source ...; set +a'), so
# plain NAME=value assignments are enough; quote a value only if it
# contains spaces or shell metacharacters.

# (required) Path or URI of the local restic repository this host backs
# up to (and prunes, per the keep_policy in this script). Passed to
# restic as RESTIC_REPOSITORY.
RESTIC_REPOSITORY=/srv/backups/restic

# (required) The 'pass' entry holding the password for the local
# repository above. Only read by 'backup prime', which caches the
# password in the kernel persistent keyring (see restic-password-command)
# so cron-driven runs don't depend on a live gpg-agent.
BACKUP_PASS_ENTRY=host/$host/backups/restic

# (optional) The 'pass' entry holding the password for the REMOTE
# repository that 'backup push' copies snapshots to via 'restic copy'.
# Set this only if the remote repository was initialized with a
# different password than the local one above. When set, 'backup prime'
# also caches this password (under its own keyring key), and
# 'backup push'/'full' use it to authenticate to the remote side of the
# copy. When unset, the remote repository is assumed to share the local
# repository's password.
#BACKUP_REMOTE_PASS_ENTRY=host/$host/backups/restic-remote

# (optional) Which ssh key 'backup push' should use to reach the remote
# repository: a fingerprint, key file path or key comment. Passed to
# cron-ssh as CRON_SSH_KEY_DESCRIPTION. Without it (and without an
# IdentityFile in ~/.ssh/config for the host), cron-ssh tries every key
# it finds, which can trip the server's brute-force penalties.
#BACKUP_SSH_KEY_DESCRIPTION=user@$host

# (optional) Override the command used to fetch the local repository's
# restic password at backup time. Defaults to
# ~/scripts/restic-password-command, which reads the password primed by
# 'backup prime' from the kernel persistent keyring. Only set this if you
# have a different mechanism for supplying the password.
#RESTIC_PASSWORD_COMMAND=/path/to/custom-password-command

# (optional) Report what happens as messnet events (restic.commit.v1,
# restic.forget.v1, restic.prime.v1, restic.status.v1) when the 'messnet'
# and 'jq' commands are installed.  Set to 0 to turn that off.
#BACKUP_MESSNET=0
EOF
}

# ---- dispatch ---------------------------------------------------------

if [[ $# -eq 0 ]] || [[ "${1:-}" == --help ]] || [[ "${1:-}" == -h ]]; then
    eval "$(argc --argc-eval "$0" "$@")" 2>&1 | sed "s|@@host@@|$host|g" >&2
    exit 0
fi

eval "$(argc --argc-eval "$0" "$@")"
