#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
#
# Sets up an Asterisk or FreePBX server for AI on the Line, and checks it.
# Run it on the PBX as root:
#
#   ./setup-pbx.sh --agent-host 192.168.1.20            set up for outgoing calls
#   ./setup-pbx.sh --agent-host 192.168.1.20 --screener --token <API_TOKEN>
#                                                     ...and the call screener
#   ./setup-pbx.sh --check                            only check, change nothing
#   ./setup-pbx.sh --uninstall                        remove what it added
#
# Each run sets the PBX up as its options say, and starts by listing what it is
# about to do. So a run without --screener REMOVES a screener set up earlier:
# that is how you take the screener out and keep outgoing calls. Add --dry-run
# to read the plan and the files it would write without changing anything.
#
# What it changes, all in its own files so nothing of yours is edited:
#   /etc/asterisk/ai-on-the-line-*.conf, each pulled in with one #include line
#   (in the *_custom.conf files on FreePBX, the main .conf files otherwise);
#   an ARI user and an AMI user called ai-on-the-line; the [phone-agent] and
#   [phone-agent-hidden] dialplan contexts; /usr/local/bin/agent-recording-finish. On FreePBX also the HTTP/ARI
#   settings and a firewall trust entry for the agent's host. With --nfs, one
#   line in /etc/exports and /etc/asterisk/ai-on-the-line-recording.conf.
# At the end it prints the lines for the agent's .env and saves them in
# /root/ai-on-the-line.env (readable by root only). Running it again keeps the
# passwords, so the agent's .env stays valid, and remembers the agent's host,
# the token and the --fallback from the last run unless you give new ones.

set -u
VERSION=4
# The three paths can be pointed elsewhere to try the script out (SETUP_ETC, ...).
ETC=${SETUP_ETC:-/etc/asterisk}
NAME=ai-on-the-line
SAVED=${SETUP_SAVED:-/root/ai-on-the-line.env}
FINISH=${SETUP_FINISH:-/usr/local/bin/agent-recording-finish}
# Read by agent-recording-finish: who levels recordings, this PBX or the agent.
F_REC=$ETC/$NAME-recording.conf
EXPORTS=${SETUP_EXPORTS:-/etc/exports}
MON=/var/spool/asterisk/monitor
RAW=https://raw.githubusercontent.com/darek-margas/ai-on-the-line/main/asterisk

AGENT_HOST="" AGENT_PORT=8090 SOCKET_PORT=9092 TOKEN="" SCREENER=0 DIAL_CONTEXT=""
FALLBACK="" FALLBACK_GIVEN=0 MODE=install DRY=0 NFS=0

usage() { sed -n '4,22p' "$0" | sed 's/^# \{0,1\}//'; cat <<'EOF'

Options:
  --agent-host HOST     the Docker host running the agent, as the PBX reaches it
  --agent-port N        the agent's web port (default 8090)
  --socket-port N       the agent's AudioSocket port (default 9092)
  --dial-context CTX    the context outgoing calls go through (default from-internal
                        on FreePBX; required on plain Asterisk)
  --screener            also set up incoming calls: test extension 7990 and the
                        [ai-on-the-line-screen] context to use as a destination.
                        A run without it removes a screener set up earlier.
  --token TOKEN         the agent's API_TOKEN (needed with --screener the first
                        time; remembered after that)
  --fallback CTX,EXT,PRI  where screened callers go if the agent can't answer,
                        e.g. ext-local,vmu101,1 for 101's voicemail. Remembered
                        for later runs; "--fallback none" clears it, and callers
                        then hear a short apology instead.
  --nfs                 share the recordings with the agent's host over NFS. Asks
                        which of the two ways below; read-only when there is
                        nobody to ask.
  --nfs-ro              share all recordings read-only. This PBX levels the
                        agent's recordings (sox, or aotl-level if installed
                        here); the agent keeps its own levelled copy.
  --nfs-rw              share only the agent's recordings, read-write. The
                        agent levels them and writes the result back, so call
                        history here plays the agent's version. sox isn't needed.
  --check               only check the setup
  --uninstall           remove everything this script added
  --dry-run             show what would change, change nothing
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --agent-host|--agent-port|--socket-port|--dial-context|--token|--fallback)
            [ $# -ge 2 ] || { echo "$1 needs a value (see --help)" >&2; exit 2; } ;;
    esac
    case "$1" in
        --agent-host) AGENT_HOST="$2"; shift ;;
        --agent-port) AGENT_PORT="$2"; shift ;;
        --socket-port) SOCKET_PORT="$2"; shift ;;
        --dial-context) DIAL_CONTEXT="$2"; shift ;;
        --screener) SCREENER=1 ;;
        --token) TOKEN="$2"; shift ;;
        --fallback) FALLBACK="$2"; FALLBACK_GIVEN=1; shift ;;
        --nfs) NFS=ask ;;
        --nfs-ro) NFS=ro ;;
        --nfs-rw) NFS=rw ;;
        --check) MODE=check ;;
        --uninstall) MODE=uninstall ;;
        --dry-run) DRY=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
    shift
done

ok()   { printf '  \033[32mok\033[0m    %s\n' "$*"; }
warn() { printf '  \033[33mwarn\033[0m  %s\n' "$*"; WARNINGS=$((WARNINGS + 1)); }
bad()  { printf '  \033[31mfail\033[0m  %s\n' "$*"; FAILURES=$((FAILURES + 1)); }
step() { printf '\n%s\n' "$*"; }
run()  { if [ "$DRY" = 1 ]; then echo "  would run: $*" >&2; return 1; else "$@"; fi; }  # dry: never "ok"
WARNINGS=0 FAILURES=0 MANUAL=0

if [ "$NFS" = ask ]; then
    NFS=ro
    if [ "$MODE" = install ] && [ -t 0 ]; then
        cat <<EOF

Recordings of the agent's calls: each side is recorded on its own, then levelled
and mixed, because one side of a phone call is usually much quieter.

  1) This PBX does it (sox, or aotl-level if you install it here).
     All recordings are shared read-only: the agent can read them and change none.
     The agent also levels its own copy for its call page and emails.
  2) The agent does it and writes the result back.
     Only $MON/phone-agent is shared, read-write: the agent's host can
     change or delete the agent's recordings, and sees no others.
     Call history here plays the agent's version. sox isn't needed.

EOF
        read -r -p "Choice [1]: " answer
        [ "$answer" = 2 ] && NFS=rw
    fi
fi

[ "$(id -u)" = 0 ] || { echo "Run this as root on the PBX." >&2; exit 1; }
command -v asterisk >/dev/null || { echo "Asterisk isn't installed here." >&2; exit 1; }
ast() { asterisk -rx "$1" 2>/dev/null; }
ast "core show version" | grep -q Asterisk || { echo "Asterisk isn't running (asterisk -rx failed)." >&2; exit 1; }

FREEPBX=0
command -v fwconsole >/dev/null && FREEPBX=1
AST_VERSION=$(ast "core show version" | sed -n 's/^Asterisk \([0-9][0-9.]*\).*/\1/p' | head -1)
AST_MAJOR=${AST_VERSION%%.*}

# Where our #include lines go.
if [ "$FREEPBX" = 1 ]; then
    INC_EXT=$ETC/extensions_custom.conf
    INC_ARI=$ETC/ari_additional_custom.conf
    INC_AMI=$ETC/manager_custom.conf
    [ -n "$DIAL_CONTEXT" ] || DIAL_CONTEXT=from-internal
else
    INC_EXT=$ETC/extensions.conf
    INC_ARI=$ETC/ari.conf
    INC_AMI=$ETC/manager.conf
fi
F_EXT=$ETC/$NAME-extensions.conf
F_ARI=$ETC/$NAME-ari.conf
F_AMI=$ETC/$NAME-manager.conf
F_TEST=$ETC/$NAME-test.conf  # FreePBX: makes test extension 7990 dialable from phones

# --- helpers -----------------------------------------------------------------

saved() {  # a value from the last run, so passwords survive a re-run
    [ -f "$SAVED" ] && sed -n "s/^$1=//p" "$SAVED" | tail -1
}

newpass() { head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32; }

add_include() {  # add_include <file> <included file>
    local line="#include $2"
    [ -f "$1" ] || { [ "$DRY" = 1 ] && { echo "  would create $1"; return; }; touch "$1"; }
    if grep -qxF "$line" "$1"; then
        ok "$1 already includes $(basename "$2")"
    elif [ "$DRY" = 1 ]; then
        echo "  would add to $1: $line"
    else
        # No blank line: --uninstall deletes exactly these two lines and the file is as it was.
        [ -s "$1" ] && [ "$(tail -c 1 "$1")" != "" ] && echo >> "$1"
        printf '; AI on the Line, added by setup-pbx.sh\n%s\n' "$line" >> "$1"
        ok "added #include $(basename "$2") to $1"
    fi
}

remove_include() {
    [ -f "$1" ] || return 0
    if grep -q "$(basename "$2")" "$1"; then
        run sed -i "\|^; AI on the Line, added by setup-pbx.sh\$|{N;\|\n#include $2\$|d}" "$1" \
            && ok "removed the #include from $1"
    fi
}

urlencode() {  # for a value inside form data in the dialplan
    local s=$1 i c
    for ((i = 0; i < ${#s}; i++)); do
        c=${s:i:1}
        case $c in [A-Za-z0-9._~-]) printf '%s' "$c" ;; *) printf '%%%02X' "'$c" ;; esac
    done
}

write_file() {  # write_file <path> <mode>; content on stdin
    local tmp; tmp=$(mktemp)
    cat > "$tmp"
    if [ "$DRY" = 1 ]; then
        echo "  would write $1:"; sed 's/^/      /; s/\(secret\|password\) *=.*/\1 = (hidden)/; s/token=[^&)]*/token=(hidden)/' "$tmp"; rm -f "$tmp"; return
    fi
    install -m "$2" -o root -g "$(id -gn asterisk 2>/dev/null || echo root)" "$tmp" "$1"
    rm -f "$tmp"
    ok "wrote $1"
}

in_trusted() {  # is the address inside one of the firewall's trusted networks?
    fwconsole firewall list trusted 2>/dev/null | grep -oE '[0-9.]+(/[0-9]+)?' | python3 -c '
import ipaddress, sys
ip = ipaddress.ip_address(sys.argv[1])
sys.exit(0 if any(ip in ipaddress.ip_network(n.strip(), strict=False) for n in sys.stdin if n.strip()) else 1)
' "$1" 2>/dev/null
}

context_elsewhere() {  # is [ctx] defined in a dialplan file that isn't ours?
    grep -lE "^\[$1\]" $ETC/extensions*.conf 2>/dev/null | grep -v "$F_EXT" | head -1
}

# --- checks (used by every mode) -----------------------------------------------

check() {
    step "Asterisk"
    if [ "${AST_MAJOR:-0}" -ge 18 ] 2>/dev/null; then ok "Asterisk $AST_VERSION"; else bad "Asterisk $AST_VERSION: 18 or newer is needed for AudioSocket"; fi
    [ "$FREEPBX" = 1 ] && ok "FreePBX $(fwconsole -V 2>/dev/null | grep -oE '[0-9]+(\.[0-9]+)+' | tail -1)"
    if [ -n "$(context_elsewhere phone-agent)" ]; then
        MANUAL=1; ok "[phone-agent] is set up by hand in $(context_elsewhere phone-agent); checking that setup"
    fi

    for m in res_audiosocket chan_audiosocket; do
        if ast "module show like $m" | grep -q "$m.so"; then ok "$m loaded"
        else bad "$m isn't loaded (asterisk -rx 'module load $m.so'; on FreePBX also check Admin > Asterisk Modules)"; fi
    done
    ast "module show like res_ari.so" | grep -q res_ari.so && ok "res_ari loaded" || bad "res_ari isn't loaded"
    ast "module show like func_curl" | grep -q func_curl && ok "func_curl loaded (screener)" || warn "func_curl isn't loaded: the screener needs it"

    step "HTTP, ARI and AMI"
    local http; http=$(ast "http show status")
    if echo "$http" | grep -q "Server Enabled"; then
        ok "HTTP server: $(echo "$http" | sed -n 's/.*Server Enabled and Bound to \(.*\)/\1/p' | head -1)"
        echo "$http" | grep "^Server Enabled" | grep -q "Bound to 127.0.0.1" && bad "HTTP only listens on 127.0.0.1: the agent's host can't reach ARI"
        echo "$http" | grep -q "/ari/" && ok "ARI is served" || bad "ARI isn't served over HTTP"
        echo "$http" | grep -q "/rawman" && ok "AMI over HTTP (/rawman) is served" || warn "AMI over HTTP isn't served: keypresses fall back to in-band tones (manager.conf: webenabled = yes)"
    else
        bad "Asterisk's HTTP server isn't running"
    fi
    local ari_users; ari_users=$(ast "ari show users" | awk 'NR > 2 {print $NF}' | paste -sd, -)
    if ast "ari show users" | grep -qw "$NAME"; then ok "ARI user $NAME exists"
    elif [ "$MANUAL" = 1 ] && [ -n "$ari_users" ]; then ok "ARI users: $ari_users (the agent's .env names the one it uses)"
    else bad "no ARI user $NAME"; fi
    if ast "manager show user $NAME" | grep -q "username: $NAME"; then ok "AMI user $NAME exists"
    elif [ "$MANUAL" = 1 ]; then
        # FreePBX has a dozen AMI users of its own; show the ones that look like the agent's.
        local mine; mine=$(ast "manager show users" | awk 'NF == 1 && $1 !~ /^-/ && $1 != "username" {print $1}' | grep -iE 'agent|ai-on-the-line' | paste -sd, -)
        [ -n "$mine" ] && ok "AMI user: $mine (the agent's .env names the one it uses)" || warn "no AMI user for the agent: keypresses fall back to in-band tones"
    else warn "no AMI user $NAME: keypresses fall back to in-band tones"; fi

    step "Dialplan"
    if ast "dialplan show phone-agent" | grep -q "AudioSocket"; then ok "[phone-agent] context loaded"; else bad "[phone-agent] context not loaded"; fi
    if [ -n "$DIAL_CONTEXT" ]; then
        if ast "dialplan show $DIAL_CONTEXT" | grep -q "Context '$DIAL_CONTEXT'"; then ok "outgoing calls go through [$DIAL_CONTEXT]"
        else bad "context [$DIAL_CONTEXT] for outgoing calls doesn't exist"; fi
    fi
    if ast "dialplan show phone-agent-hidden" | grep -q "PRES_SV"; then
        ok "[phone-agent-hidden] loaded (calls with the caller ID withheld)"
        # A trunk that doesn't trust the far end with a private identity drops the request.
        local untrusted; untrusted=$(ast "pjsip show endpoints" | awk '/^ *Endpoint:/ {print $2}' | cut -d/ -f1 | while read -r e; do
            [ -n "$e" ] && ast "pjsip show endpoint $e" | grep -qE "^ *outbound_auth *: *[^ ]" \
                && ast "pjsip show endpoint $e" | grep -qE "^ *trust_id_outbound *: *false" && echo "$e"; done | paste -sd, -)
        [ -n "$untrusted" ] && warn "trunk $untrusted has trust_id_outbound=no: a call that withholds the caller ID will still show it (see docs/dialling.md)"
    else warn "[phone-agent-hidden] not loaded: calls can't withhold the caller ID"; fi
    if ast "dialplan show ai-on-the-line-screen" | grep -q "Context"; then ok "screener destination [ai-on-the-line-screen] loaded"; fi
    [ -x "$FINISH" ] && ok "$FINISH installed" || warn "$FINISH missing: recordings won't be levelled or listed in call history"
    local level=pbx
    [ -r "$F_REC" ] && grep -q '^LEVEL=agent' "$F_REC" && level=agent
    if [ "$level" = agent ]; then ok "recordings are levelled by the agent and written back ($F_REC)"
    elif [ -x /usr/local/bin/aotl-level ]; then ok "recordings are levelled here with aotl-level"
    elif command -v sox >/dev/null; then ok "recordings are levelled here with sox"
    else warn "sox missing: recordings won't be levelled here (apt-get install sox, or share them with --nfs-rw and let the agent do it)"; fi

    step "Recordings"
    local mon=$MON
    [ -d "$mon/phone-agent" ] && ok "$mon/phone-agent exists ($(ls "$mon/phone-agent" 2>/dev/null | grep -c '\.wav$') files)" || ok "$mon/phone-agent will be created by the first call"
    if command -v exportfs >/dev/null && exportfs -v 2>/dev/null | grep -q "$mon"; then
        ok "NFS export of $mon to $(exportfs -v | tr -s ' \t\n' ' ' | grep -oE "$mon [^ (]+" | head -1 | cut -d' ' -f2)"
    else ok "no NFS export of $mon (optional: --nfs, or see the guide)"; fi

    if [ -n "$AGENT_HOST" ]; then
        step "The agent at $AGENT_HOST"
        if command -v curl >/dev/null && curl -s -m 4 -o /dev/null "http://$AGENT_HOST:$AGENT_PORT/"; then ok "web port $AGENT_PORT reachable"
        else warn "can't reach http://$AGENT_HOST:$AGENT_PORT/ from here (agent not started yet, or a firewall)"; fi
        if (exec 3<>"/dev/tcp/$AGENT_HOST/$SOCKET_PORT") 2>/dev/null; then ok "AudioSocket port $SOCKET_PORT reachable"
        else warn "can't reach $AGENT_HOST:$SOCKET_PORT from here (agent not started yet, or a firewall)"; fi
    fi
}

# --- uninstall -----------------------------------------------------------------

if [ "$MODE" = uninstall ]; then
    step "Removing AI on the Line from this PBX$([ "$DRY" = 1 ] && echo ' (dry run)')"
    echo "  This removes the dialplan contexts, the screener, test extension 7990 and the"
    echo "  ARI and AMI users called $NAME, then reloads. Outgoing and screened calls stop."
    remove_include "$INC_EXT" "$F_EXT"; remove_include "$INC_EXT" "$F_TEST"
    remove_include "$INC_ARI" "$F_ARI"; remove_include "$INC_AMI" "$F_AMI"
    for f in "$F_EXT" "$F_TEST" "$F_ARI" "$F_AMI"; do [ -f "$f" ] && run rm -f "$f" && ok "removed $f"; done
    if [ "$FREEPBX" = 1 ]; then run fwconsole reload >/dev/null; else run asterisk -rx "core reload" >/dev/null; fi
    echo; echo "Left in place: $FINISH, $F_REC, $SAVED, recordings, and any NFS export. The HTTP/ARI settings are unchanged."
    echo "If an inbound route or Custom Destination points at ai-on-the-line-screen,s,1, point it somewhere else: those calls now fail."
    exit 0
fi

if [ "$MODE" = check ]; then
    [ -n "$DIAL_CONTEXT" ] || DIAL_CONTEXT=$(saved DIAL_CONTEXT)
    [ -n "$AGENT_HOST" ] || AGENT_HOST=$(saved AGENT_HOST)
    check
    printf '\n%d failed, %d warnings.\n' "$FAILURES" "$WARNINGS"
    exit $((FAILURES > 0))
fi

# --- install -------------------------------------------------------------------

HOST_FROM="--agent-host"
if [ -z "$AGENT_HOST" ]; then AGENT_HOST=$(saved AGENT_HOST); HOST_FROM="the last run"; fi
[ -n "$AGENT_HOST" ] || { echo "--agent-host is required (the Docker host running the agent). See --help." >&2; exit 2; }
[ -n "$DIAL_CONTEXT" ] || DIAL_CONTEXT=$(saved DIAL_CONTEXT)
[ -n "$DIAL_CONTEXT" ] || { echo "On plain Asterisk, give --dial-context: the context your phones dial out through." >&2; exit 2; }
TOKEN_FROM="--token"
if [ "$SCREENER" = 1 ] && [ -z "$TOKEN" ]; then TOKEN=$(saved PHONE_AGENT_TOKEN); TOKEN_FROM="the last run"; fi
[ "$SCREENER" = 0 ] || [ -n "$TOKEN" ] || { echo "--screener needs --token (the agent's API_TOKEN)." >&2; exit 2; }
FALLBACK_FROM="--fallback"
if [ "$SCREENER" = 1 ]; then
    if [ "$FALLBACK_GIVEN" = 0 ]; then FALLBACK=$(saved AGENT_FALLBACK); FALLBACK_FROM="the last run"; fi
    [ "$FALLBACK" = none ] && FALLBACK=""
    if [ -n "$FALLBACK" ] && ! [[ "$FALLBACK" =~ ^[A-Za-z0-9_-]+,[A-Za-z0-9_*#-]+,[A-Za-z0-9_]+$ ]]; then
        echo "--fallback must be context,extension,priority (e.g. ext-local,vmu101,1), not '$FALLBACK'." >&2; exit 2
    fi
fi
# A screener from an earlier run (also one written by an older version of this script).
HAD_SCREENER=0
grep -q '^\[phone-agent-inbound\]' "$F_EXT" 2>/dev/null && HAD_SCREENER=1

for ctx in phone-agent phone-agent-hidden phone-agent-inbound; do
    other=$(context_elsewhere "$ctx")
    if [ -n "$other" ] && [ "$DRY" = 1 ] && [ "${SHOW_PLAN:-}" = 1 ]; then
        echo "  [$ctx] is already defined in $other: a real run would stop here (SHOW_PLAN=1 shows the plan anyway)"
    elif [ -n "$other" ]; then
        echo "[$ctx] is already defined in $other. Remove it there first (it looks like a manual setup), or keep the manual setup and skip this script." >&2
        exit 1
    fi
done

# IPv4: the AMI permit line below has an IPv4 mask, and so does the address read from "ip route".
AGENT_IP=$(getent ahostsv4 "$AGENT_HOST" | awk '{print $1; exit}')
[ -n "$AGENT_IP" ] || AGENT_IP=$AGENT_HOST
ARI_PASS=$(saved ARI_PASSWORD); [ -n "$ARI_PASS" ] || ARI_PASS=$(newpass)
AMI_PASS=$(saved AMI_PASSWORD); [ -n "$AMI_PASS" ] || AMI_PASS=$(newpass)
PBX_ADDR=$(ip route get "$AGENT_IP" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
[ -n "$PBX_ADDR" ] || PBX_ADDR=$(hostname -I | awk '{print $1}')

echo "AI on the Line PBX setup v$VERSION: Asterisk $AST_VERSION$([ "$FREEPBX" = 1 ] && echo " with FreePBX"), agent at $AGENT_HOST ($AGENT_IP)$([ "$DRY" = 1 ] && echo ', dry run')"

step "This run will$([ "$DRY" = 1 ] && echo ' (dry run: it only shows it)')"
plan() { printf '  - %s\n' "$*"; }
plan "use the agent at $AGENT_HOST, web port $AGENT_PORT, AudioSocket port $SOCKET_PORT (host from $HOST_FROM)"
plan "send outgoing calls through [$DIAL_CONTEXT]"
plan "add [phone-agent-hidden] for calls that withhold your caller ID (used only if the agent's .env has DIAL_HIDE_NUMBER_ENDPOINT)"
if [ -n "$(saved ARI_PASSWORD)" ]; then plan "keep the ARI and AMI passwords from the last run, so the agent's .env stays valid"
else plan "create the ARI and AMI users '$NAME' with new passwords, for the agent's .env"; fi
if [ "$SCREENER" = 1 ]; then
    plan "$([ "$HAD_SCREENER" = 1 ] && echo "rewrite" || echo "add") the call screener: [phone-agent-inbound], [ai-on-the-line-screen] and test extension 7990"
    plan "register incoming calls with the agent using the API token from $TOKEN_FROM"
    if [ -n "$FALLBACK" ]; then plan "send callers to $FALLBACK when the agent can't answer (from $FALLBACK_FROM)"
    else plan "play a short apology when the agent can't answer: no fallback is set (--fallback ext-local,vmu101,1 would use 101's voicemail)"; fi
elif [ "$HAD_SCREENER" = 1 ]; then
    plan "REMOVE the call screener set up earlier, because --screener wasn't given: [phone-agent-inbound], [ai-on-the-line-screen] and test extension 7990. Add --screener to keep it."
else
    plan "leave incoming calls alone (no --screener)"
fi
if [ "$NFS" = ro ]; then
    plan "share $MON read-only with $AGENT_IP over NFS; this PBX levels the agent's recordings"
    grep -qF "$MON/phone-agent $AGENT_IP(rw," "$EXPORTS" 2>/dev/null && plan "REMOVE the read-write share of $MON/phone-agent set up earlier"
elif [ "$NFS" = rw ]; then
    plan "share $MON/phone-agent read-write with $AGENT_IP over NFS; the agent levels its recordings and writes them back"
    grep -qF "$MON $AGENT_IP(ro," "$EXPORTS" 2>/dev/null && plan "REMOVE the read-only share of all of $MON set up earlier: the agent will see only its own recordings"
else plan "leave NFS and who levels recordings as they are (no --nfs)"; fi
plan "reload $([ "$FREEPBX" = 1 ] && echo "FreePBX (fwconsole reload)" || echo "ARI, AMI and the dialplan")"

step "Modules"
for m in res_audiosocket chan_audiosocket; do
    if ast "module show like $m" | grep -q "$m.so"; then ok "$m loaded"
    else run asterisk -rx "module load $m.so" >/dev/null
        ast "module show like $m" | grep -q "$m.so" && ok "loaded $m" || bad "$m isn't available in this Asterisk build"
    fi
done
if [ "$FREEPBX" = 1 ] && [ -f $ETC/modules.conf ] && grep -qE "^noload *=> *(res|chan)_audiosocket" $ETC/modules*.conf 2>/dev/null; then
    warn "AudioSocket is in a noload line in modules.conf; it won't survive a restart until that line goes"
fi

step "HTTP and ARI"
if [ "$FREEPBX" = 1 ]; then
    for kv in HTTPENABLED=1 HTTPBINDADDRESS=0.0.0.0 ENABLE_ARI=1; do
        k=${kv%%=*}; v=${kv#*=}
        cur=$(fwconsole setting "$k" 2>/dev/null | sed -n 's/.*\[\(.*\)\].*/\1/p' | tail -1)
        if [ "$cur" = "$v" ] || { [ "$k" != HTTPBINDADDRESS ] && [ "$cur" = true ]; }; then ok "$k already $cur"
        elif [ "$DRY" = 1 ]; then echo "  would set $k to $v (now ${cur:-unset})"
        elif fwconsole setting "$k" "$v" >/dev/null 2>&1; then ok "set $k to $v (was ${cur:-unset})"
        else warn "couldn't set $k: set it in Settings > Advanced Settings"; fi
    done
else
    ast "http show status" | grep -q "Server Enabled" && ok "HTTP server enabled" \
        || bad "the HTTP server is off: set enabled = yes and bindaddr = 0.0.0.0 in [general] of $ETC/http.conf"
    grep -qE "^\s*enabled\s*=\s*yes" $ETC/ari.conf 2>/dev/null && ok "ARI enabled" \
        || bad "ARI is off: set enabled = yes in [general] of $ETC/ari.conf"
fi
write_file "$F_ARI" 640 <<EOF
; AI on the Line: ARI user the agent places calls with. Written by setup-pbx.sh.
[$NAME]
type = user
read_only = no
password = $ARI_PASS
password_format = plain
EOF
add_include "$INC_ARI" "$F_ARI"

step "AMI user for keypresses"
write_file "$F_AMI" 640 <<EOF
; AI on the Line: AMI user that sends real keypresses (DTMF). Written by setup-pbx.sh.
[$NAME]
secret = $AMI_PASS
deny = 0.0.0.0/0.0.0.0
permit = $AGENT_IP/255.255.255.255
read = call
write = call
webenabled = yes
EOF
add_include "$INC_AMI" "$F_AMI"

step "Dialplan"
{
cat <<'EOF'
; AI on the Line dialplan. Written by setup-pbx.sh; re-run it instead of editing.
;
; [phone-agent]: the agent originates calls over ARI; when the far end answers,
; the call lands here, is recorded (both sides together and each on its own),
; and its audio goes to the agent over AudioSocket at 16 kHz (AUDIO_RATE=16000).
[phone-agent]
exten => s,1,NoOp(AI on the Line call ${AGENT_UUID})
 same => n,Set(CDR(userfield)=phone-agent:${AGENT_UUID})
 same => n,Set(AGENT_DEST=${CUT(CHANNEL,/,2)})
 same => n,Set(AGENT_RECDIR=/var/spool/asterisk/monitor/${STRFTIME(${EPOCH},,%Y/%m/%d)})
 same => n,Set(AGENT_RECNAME=agent-out-${FILTER(0-9A-Za-z,${CUT(AGENT_DEST,@,1)})}-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${AGENT_UUID}.wav)
 same => n,Set(CDR(recordingfile)=${AGENT_RECNAME})
 same => n,MixMonitor(phone-agent/${AGENT_UUID}.wav,r(/var/spool/asterisk/monitor/phone-agent/${AGENT_UUID}-rx.wav)t(/var/spool/asterisk/monitor/phone-agent/${AGENT_UUID}-tx.wav),/usr/local/bin/agent-recording-finish ${AGENT_UUID} ${AGENT_RECDIR} ${AGENT_RECNAME})
 same => n,Dial(AudioSocket/${AGENT_SOCKET}/${AGENT_UUID}/c(slin16))
 same => n,Hangup()

; [phone-agent-owner]: your own line when the agent brings you into a call
; (HANDOVER_01 and so on in its .env). It rings you over ARI; when you answer, your audio
; goes to the agent on a connection of its own. The two lines are never bridged
; here: the agent passes the audio across, so it knows which line a voice is on.
[phone-agent-owner]
exten => s,1,NoOp(AI on the Line: owner's line ${AGENT_UUID})
 same => n,Set(CDR(userfield)=phone-agent-owner:${AGENT_UUID})
 same => n,Dial(AudioSocket/${AGENT_SOCKET}/${AGENT_UUID}/c(slin16))
 same => n,Hangup()

; [phone-agent-hidden]: calls the agent places with your caller ID withheld
; (DIAL_HIDE_NUMBER_ENDPOINT in its .env) start here instead of in the usual
; context. The caller ID is marked private, then the call is dialled as usual.
; FreePBX restores the two *_SV variables in its outbound caller ID step; plain
; Asterisk goes by CALLERID(...-pres). The trunk must pass it on: for PJSIP,
; trust_id_outbound=yes with send_pai or send_rpid.
[phone-agent-hidden]
exten => _[+0-9].,1,Set(__CALLINGNAMEPRES_SV=prohib_not_screened)
 same => n,Set(__CALLINGNUMPRES_SV=prohib_not_screened)
 same => n,Set(CALLERID(name-pres)=prohib_not_screened)
 same => n,Set(CALLERID(num-pres)=prohib_not_screened)
EOF
cat <<EOF
 same => n,Goto($DIAL_CONTEXT,\${EXTEN},1)
EOF
if [ "$SCREENER" = 1 ]; then
cat <<'EOF'

; [phone-agent-inbound]: tell the agent a call is coming (who, forwarded from
; where, which profile), then connect the audio. If the agent is down or busy,
; the caller goes to AGENT_FALLBACK, or hears a short apology. The agent's
; address is set here unless globals_custom.conf already has it; the token is
; in the CURL call below.
[phone-agent-inbound]
EOF
cat <<EOF
exten => s,1,ExecIf(\$["\${PHONE_AGENT_URL}" = ""]?Set(PHONE_AGENT_URL=http://$AGENT_HOST:$AGENT_PORT))
 same => n,ExecIf(\$["\${PHONE_AGENT_SOCKET}" = ""]?Set(PHONE_AGENT_SOCKET=$AGENT_HOST:$SOCKET_PORT))
EOF
# The token goes inside the CURL call: Asterisk logs every Set() with its values,
# so a step that sets it would write it to the log on every call.
sed "s|@TOKEN@|$(urlencode "$TOKEN")|" <<'EOF'
 same => n,Set(AGENT_UUID=${FILTER(0-9a-f-,${SHELL(cat /proc/sys/kernel/random/uuid)})})
 same => n,Set(AGENT_PROFILE=${IF($["${AGENT_PROFILE}" = ""]?screener:${AGENT_PROFILE})})
 same => n,Set(AGENT_DIVERTED=)
 same => n,ExecIf($["${CHANNEL(channeltype)}" = "PJSIP"]?Set(AGENT_DIVERTED=${PJSIP_HEADER(read,Diversion)}))
 same => n,Set(CURLOPT(conntimeout)=3)
 same => n,Set(CURLOPT(httptimeout)=10)
 same => n,Set(AGENT_REPLY=${CURL(${PHONE_AGENT_URL}/inbound,token=@TOKEN@&uuid=${AGENT_UUID}&profile=${AGENT_PROFILE}&caller=${URIENCODE(${CALLERID(num)})}&diverted=${URIENCODE(${AGENT_DIVERTED})})})
; Only the letters of the reply are compared: a quote mark in it (a proxy's error
; page, say) would break the expression, and a broken expression lets the call through.
 same => n,GotoIf($["${FILTER(a-z,${AGENT_REPLY})}" != "ok"]?unavailable)
 same => n,Set(CDR(userfield)=phone-agent-in:${AGENT_UUID})
 same => n,Set(AGENT_RECDIR=/var/spool/asterisk/monitor/${STRFTIME(${EPOCH},,%Y/%m/%d)})
 same => n,Set(AGENT_RECNAME=agent-in-${FILTER(0-9A-Za-z,${CALLERID(num)})}-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${AGENT_UUID}.wav)
 same => n,Set(CDR(recordingfile)=${AGENT_RECNAME})
 same => n,MixMonitor(phone-agent/${AGENT_UUID}.wav,r(/var/spool/asterisk/monitor/phone-agent/${AGENT_UUID}-rx.wav)t(/var/spool/asterisk/monitor/phone-agent/${AGENT_UUID}-tx.wav),/usr/local/bin/agent-recording-finish ${AGENT_UUID} ${AGENT_RECDIR} ${AGENT_RECNAME})
 same => n,Dial(AudioSocket/${PHONE_AGENT_SOCKET}/${AGENT_UUID}/c(slin16))
 same => n,Hangup()
 same => n(unavailable),NoOp(The agent did not take the call: ${AGENT_REPLY})
 same => n,GotoIf($["${AGENT_FALLBACK}" != ""]?${AGENT_FALLBACK})
 same => n,Answer()
 same => n,Playback(im-sorry&cannot-complete-temp-error)
 same => n,Hangup()
EOF
cat <<EOF

; [ai-on-the-line-screen]: the screener as a destination (inbound route, time
; condition, IVR). On FreePBX add it under Admin > Custom Destinations as
; ai-on-the-line-screen,s,1.
[ai-on-the-line-screen]
exten => s,1,Set(AGENT_FALLBACK=$FALLBACK)
 same => n,Goto(phone-agent-inbound,s,1)

; Test extension: dial 7990 from a handset to talk to the screener.
[ai-on-the-line-test]
exten => 7990,1,Goto(phone-agent-inbound,s,1)
EOF
fi
} | write_file "$F_EXT" 640
add_include "$INC_EXT" "$F_EXT"
if [ "$SCREENER" = 1 ]; then
    if [ "$FREEPBX" = 1 ]; then
        printf '; AI on the Line: lets phones dial test extension 7990. Written by setup-pbx.sh.\n[from-internal-custom]\ninclude => ai-on-the-line-test\n' \
            | write_file "$F_TEST" 640
        add_include "$INC_EXT" "$F_TEST"
    else
        warn "add 'include => ai-on-the-line-test' to the context your phones use, to reach test extension 7990"
    fi
else
    # No screener in this run: nothing may be left pointing at contexts that are gone.
    if [ -f "$F_TEST" ] || grep -q "$(basename "$F_TEST")" "$INC_EXT" 2>/dev/null; then
        remove_include "$INC_EXT" "$F_TEST"
        [ -f "$F_TEST" ] && run rm -f "$F_TEST" && ok "removed $F_TEST (test extension 7990)"
    fi
    if [ "$HAD_SCREENER" = 1 ]; then
        [ "$DRY" = 1 ] && echo "  would remove the call screener" || ok "removed the call screener"
        warn "if an inbound route or Custom Destination points at ai-on-the-line-screen,s,1, point it somewhere else: those calls now fail"
        [ "$FREEPBX" = 1 ] || warn "remove 'include => ai-on-the-line-test' from your phones' context if you added it"
    fi
fi

step "Recording finisher"
SRC="$(dirname "$0")/agent-recording-finish"
if [ -f "$SRC" ]; then run install -m 755 "$SRC" "$FINISH" && ok "installed $FINISH"
elif command -v curl >/dev/null; then run curl -fsSL -o "$FINISH" "$RAW/agent-recording-finish" && run chmod 755 "$FINISH" && ok "downloaded $FINISH"
else warn "couldn't install $FINISH: copy it from the repo's asterisk folder"; fi
run install -d -m 775 -o asterisk -g asterisk $MON/phone-agent 2>/dev/null
if [ "$NFS" = rw ] || [ "$NFS" = ro ]; then
    level=$([ "$NFS" = rw ] && echo agent || echo pbx)
    if [ "$DRY" = 1 ]; then echo "  would write $F_REC: LEVEL=$level"
    else printf '# Written by setup-pbx.sh. Who levels recordings of agent calls: pbx (this server) or agent.\nLEVEL=%s\n' "$level" > "$F_REC" \
        && ok "recordings will be levelled by $([ "$level" = agent ] && echo "the agent" || echo "this PBX") ($F_REC)"; fi
fi
if [ -r "$F_REC" ] && grep -q '^LEVEL=agent' "$F_REC"; then :
elif [ -x /usr/local/bin/aotl-level ]; then ok "aotl-level installed: used in place of sox"
elif command -v sox >/dev/null; then ok "sox installed"
else warn "sox missing (apt-get install sox): recordings won't be levelled here"; fi

if [ "$FREEPBX" = 1 ] && fwconsole firewall list trusted >/dev/null 2>&1; then
    step "FreePBX firewall"
    if in_trusted "$AGENT_IP"; then ok "$AGENT_IP is already in the Trusted zone"
    else run fwconsole firewall trust "$AGENT_IP" >/dev/null && ok "trusted $AGENT_IP (ARI, AMI and NFS from the agent's host)"; fi
fi

if [ "$NFS" = ro ] || [ "$NFS" = rw ]; then
    step "Sharing recordings over NFS"
    command -v exportfs >/dev/null || run apt-get install -y nfs-kernel-server >/dev/null
    uid=$(id -u asterisk) gid=$(id -g asterisk)
    opts="all_squash,anonuid=$uid,anongid=$gid,no_subtree_check,sync"
    # One or the other, never both: a share inside another share of the same
    # disk takes the outer one's options on NFSv4, so read-write would not hold.
    if [ "$NFS" = rw ]; then line="$MON/phone-agent $AGENT_IP(rw,$opts)" other="$MON $AGENT_IP(ro,"
    else line="$MON $AGENT_IP(ro,$opts)" other="$MON/phone-agent $AGENT_IP(rw,"; fi
    if grep -qF "$other" "$EXPORTS" 2>/dev/null; then
        if [ "$DRY" = 1 ]; then echo "  would remove from $EXPORTS: $(grep -F "$other" "$EXPORTS")"
        else cp -p "$EXPORTS" "$EXPORTS.$NAME.bak" && grep -vF "$other" "$EXPORTS.$NAME.bak" > "$EXPORTS"
            ok "removed the other share from $EXPORTS (copy of the file before: $EXPORTS.$NAME.bak)"; fi
    fi
    if grep -qF "$line" "$EXPORTS" 2>/dev/null; then [ "$DRY" = 1 ] || exportfs -ra; ok "already exported to $AGENT_IP"
    elif [ "$DRY" = 1 ]; then echo "  would add to $EXPORTS: $line"
    else echo "$line" >> "$EXPORTS" && exportfs -ra && ok "exported $([ "$NFS" = rw ] && echo "$MON/phone-agent read-write" || echo "$MON read-only") to $AGENT_IP"; fi
fi

step "Reloading"
if [ "$FREEPBX" = 1 ]; then run fwconsole reload >/dev/null && ok "fwconsole reload"
else
    for c in "module reload res_ari.so" "manager reload" "dialplan reload"; do run asterisk -rx "$c" >/dev/null; done
    ok "reloaded ARI, AMI and the dialplan"
fi

if [ "$DRY" = 0 ]; then
    umask 077
    # A screener taken out keeps its token and fallback here, for when it comes back.
    KEPT=""
    if [ "$SCREENER" = 0 ]; then KEPT=$(grep -E '^(PHONE_AGENT_TOKEN|AGENT_FALLBACK)=' "$SAVED" 2>/dev/null); fi
    cat > "$SAVED" <<EOF
# AI on the Line, written by setup-pbx.sh on $(date '+%Y-%m-%d %H:%M'). Copy the
# lines below into the agent's .env. The rest is for the next run of the script.
ARI_URL=http://$PBX_ADDR:8088/ari
ARI_USER=$NAME
ARI_PASSWORD=$ARI_PASS
AMI_URL=http://$PBX_ADDR:8088/rawman
AMI_USER=$NAME
AMI_PASSWORD=$AMI_PASS
DIAL_ENDPOINT=Local/{number}@$DIAL_CONTEXT/n
DIAL_HIDE_NUMBER_ENDPOINT=Local/{number}@phone-agent-hidden/n
AUDIOSOCKET_ADVERTISE=$AGENT_HOST:$SOCKET_PORT
AUDIO_RATE=16000
$([ "$NFS" != 0 ] && echo "RECORDINGS_DIR=/recordings")
# --- used by setup-pbx.sh ---
AGENT_HOST=$AGENT_HOST
DIAL_CONTEXT=$DIAL_CONTEXT
$([ "$SCREENER" = 1 ] && echo "PHONE_AGENT_TOKEN=$TOKEN")
$([ "$SCREENER" = 1 ] && echo "AGENT_FALLBACK=$FALLBACK")
$KEPT
EOF
fi

if [ "$DRY" = 1 ]; then
    echo; echo "Dry run: nothing was changed. Run it again without --dry-run to apply."
    exit 0
fi
check
printf '\n%d failed, %d warnings.\n' "$FAILURES" "$WARNINGS"
if [ "$DRY" = 0 ]; then
    echo
    echo "For the agent's .env (also saved in $SAVED):"
    echo
    sed -n '/^ARI_URL/,/^# ---/p' "$SAVED" | grep -v '^# ---' | grep -v '^$'
    if [ "$NFS" = ro ]; then
        echo
        echo "On the agent's host, mount the recordings and add the volume to docker-compose.yml:"
        echo "  echo '$PBX_ADDR:$MON /mnt/freepbx-monitor nfs ro,soft,timeo=50,retrans=2,_netdev,nofail,x-systemd.automount 0 0' >> /etc/fstab"
        echo "  mkdir -p /mnt/freepbx-monitor && systemctl daemon-reload"
        echo "  volumes: - /mnt/freepbx-monitor:/recordings:ro"
    elif [ "$NFS" = rw ]; then
        echo
        echo "On the agent's host, mount the agent's recordings read-write and add the volume to docker-compose.yml."
        echo "If /mnt/freepbx-monitor is mounted from an earlier read-only setup, take that line out of /etc/fstab and unmount it first."
        echo "  echo '$PBX_ADDR:$MON/phone-agent /mnt/freepbx-monitor/phone-agent nfs rw,soft,timeo=50,retrans=2,_netdev,nofail,x-systemd.automount 0 0' >> /etc/fstab"
        echo "  mkdir -p /mnt/freepbx-monitor/phone-agent && systemctl daemon-reload"
        echo "  volumes: - /mnt/freepbx-monitor/phone-agent:/recordings/phone-agent"
    fi
    [ "$SCREENER" = 1 ] && [ "$FREEPBX" = 1 ] && echo && echo "Screener: dial 7990 to try it. To route callers to it, add Admin > Custom Destinations > ai-on-the-line-screen,s,1."
    [ "$SCREENER" = 1 ] && echo "When the agent can't answer, callers $([ -n "$FALLBACK" ] && echo "go to $FALLBACK" || echo "hear a short apology (no --fallback)")."
    [ "$SCREENER" = 0 ] && [ "$HAD_SCREENER" = 1 ] && echo && echo "The call screener was removed. Run again with --screener to put it back; the token and fallback are remembered."
fi
exit $((FAILURES > 0))
