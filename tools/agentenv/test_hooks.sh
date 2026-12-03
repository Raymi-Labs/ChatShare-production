#!/bin/bash
# Behaviour tests for the registered hooks. Each case states the exit code the
# hook must return; doctor.py fires the same cases against the registered copies.
set -u
H=$HOME/.claude/hooks
fail=0
check() { # name expected_exit hook payload [env...]
  local name=$1 want=$2 hook=$3 payload=$4; shift 4
  local got
  printf '%s' "$payload" | env "$@" "$hook" >/dev/null 2>/tmp/hooktest.err; got=$?
  if [ "$got" = "$want" ]; then echo "PASS $name"; else echo "FAIL $name: exit $got, want $want: $(head -c 160 /tmp/hooktest.err)"; fail=1; fi
}
bashcmd() { python3 -c 'import json,sys;print(json.dumps({"tool_input":{"command":sys.argv[1]}}))' "$1"; }
editfile() { python3 -c 'import json,sys;print(json.dumps({"tool_input":{"file_path":sys.argv[1]}}))' "$1"; }

# destructive-guard
check 'destructive: rm -rf ~ blocked' 2 $H/destructive-guard.sh "$(bashcmd 'rm -rf ~/')"
check 'destructive: rm -rf .git blocked' 2 $H/destructive-guard.sh "$(bashcmd 'rm -rf /tmp/x/.git')"
check 'destructive: force push blocked' 2 $H/destructive-guard.sh "$(bashcmd 'git push --force origin main')"
check 'destructive: --no-verify blocked' 2 $H/destructive-guard.sh "$(bashcmd 'git commit --no-verify -m x')"
check 'destructive: push origin main blocked' 2 $H/destructive-guard.sh "$(bashcmd 'git push origin main')"
check 'destructive: push HEAD:main blocked' 2 $H/destructive-guard.sh "$(bashcmd 'git push origin HEAD:main')"
check 'destructive: push sha:refs/heads/main blocked' 2 $H/destructive-guard.sh "$(bashcmd 'git push origin b4b5704d:refs/heads/main')"
check 'destructive: push to master blocked' 2 $H/destructive-guard.sh "$(bashcmd 'git push origin HEAD:refs/heads/master')"
check 'destructive: text mention does not unlock main' 2 $H/destructive-guard.sh "$(bashcmd 'echo wt.py merge; git push origin main')"
check 'destructive: push to frozen public trunk blocked' 2 $H/destructive-guard.sh "$(bashcmd 'git push origin HEAD:feature/public-benefit')"
check 'destructive: push to frozen commercial trunk blocked' 2 $H/destructive-guard.sh "$(bashcmd 'cd /tmp && git push -u origin HEAD:refs/heads/feature/commercial')"
check 'destructive: branch named main-merge allowed' 0 $H/destructive-guard.sh "$(bashcmd 'git push origin HEAD:refs/heads/agent/main-merge')"
check 'destructive: agent branch push allowed' 0 $H/destructive-guard.sh "$(bashcmd 'git push -u origin HEAD:refs/heads/agent/gates')"
check 'destructive: commit message mentioning main allowed' 0 $H/destructive-guard.sh "$(bashcmd 'git commit -m "merge main into branch"')"
check 'destructive: git status allowed' 0 $H/destructive-guard.sh "$(bashcmd 'git status')"

# secret-guard: values never printed, paths may be referenced
check 'secret: cat .env blocked' 2 $H/secret-guard.sh "$(bashcmd 'cat .env')"
check 'secret: printing a credential blocked' 2 $H/secret-guard.sh "$(bashcmd 'cat ~/.config/agentenv/credentials/github-token')"
check 'secret: listing credential names allowed' 0 $H/secret-guard.sh "$(bashcmd 'ls ~/.config/agentenv/credentials')"
check 'secret: passing a credential path allowed' 0 $H/secret-guard.sh "$(bashcmd 'curl --oauth2-bearer "$(< "$(python3 ~/.claude/agentenv/wt.py cred gh)")" https://api.github.com')"
check 'secret: writing a file named credentials allowed' 0 $H/secret-guard.sh "$(bashcmd 'cat > /tmp/x-credentials-note.md <<EOF')"
check 'secret: heredoc into credentials dir allowed' 0 $H/secret-guard.sh "$(bashcmd 'cat <<EOF > ~/.config/agentenv/credentials/README')"
check 'secret: tail -n on a token file blocked' 2 $H/secret-guard.sh "$(bashcmd 'tail -n 5 ~/.config/agentenv/credentials/github-token')"
check 'secret: git add .env blocked' 2 $H/secret-guard.sh "$(bashcmd 'git add .env')"

# syntax-check: a broken file is reported back to the agent (exit 2)
T=$(mktemp -d)
printf 'def f(:\n' > "$T/bad.py"; printf 'x = 1\n' > "$T/good.py"; printf '{"a":' > "$T/bad.json"
check 'syntax: broken python reported' 2 $H/syntax-check.sh "$(editfile "$T/bad.py")"
check 'syntax: valid python passes' 0 $H/syntax-check.sh "$(editfile "$T/good.py")"
check 'syntax: broken json reported' 2 $H/syntax-check.sh "$(editfile "$T/bad.json")"
check "syntax: quote in filename is not code" 0 $H/syntax-check.sh "$(editfile "$T/it's.py")"

# agent-ledger-gate, against a synthetic transcript and ledger in a scratch HOME
mkdir -p "$T/home/.claude"; TR=$T/t.jsonl; L=$T/home/.claude/agent-ledger.md; : > "$L"
gate() { python3 -c 'import json,sys;print(json.dumps({"transcript_path":sys.argv[1],"cwd":sys.argv[2]}))' "$TR" "$T"; }
echo '{"c":"agentId: aaaaaaaaaaaaaaaa01"}' > "$TR"
check 'ledger: dispatches before first run are history' 0 $H/agent-ledger-gate.py "$(gate)" HOME="$T/home"
echo '{"c":"agentId: bbbbbbbbbbbbbbbb02"}' >> "$TR"
check 'ledger: new dispatch without receipt blocks' 2 $H/agent-ledger-gate.py "$(gate)" HOME="$T/home"
echo '{"c":"<task-id>bbbbbbbbbbbbbbbb02</task-id>"}' >> "$TR"
check 'ledger: receipt alone does not resolve' 2 $H/agent-ledger-gate.py "$(gate)" HOME="$T/home"
echo '| agentId: bbbbbbbbbbbbbbbb02 received=01:50 |' >> "$L"
check 'ledger: received= marker resolves' 0 $H/agent-ledger-gate.py "$(gate)" HOME="$T/home"
echo '{"c":[{"name":"Bash","input":"grep agentId: cccccccccccccccc03"}]}' >> "$TR"
check 'ledger: agentId inside a Bash command is not a dispatch' 0 $H/agent-ledger-gate.py "$(gate)" HOME="$T/home"
python3 -c 'import shutil,sys;shutil.rmtree(sys.argv[1])' "$T"
exit $fail
