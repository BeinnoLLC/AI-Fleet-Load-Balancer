#!/bin/bash
# front-watchdog.sh — restart ollama-openjev-front when :11434 stops answering (e.g. process alive but listener closed).
# Run by ollama-front-watchdog.timer every 30 s as root. Two failed probes 4 s apart are required; never restarts
# within 90 s of the service starting; at most one restart per 3 minutes.
U=ollama-openjev-front
STAMP=/run/ollama-front-watchdog.last
ok() { curl -sf -m 5 -o /dev/null http://127.0.0.1:11434/health; }
systemctl is-active --quiet $U || exit 0            # inactive: systemd's Restart=always owns that case
since=$(( $(date +%s) - $(date -d "$(systemctl show $U -p ActiveEnterTimestamp --value)" +%s) ))
[ "$since" -lt 90 ] && exit 0
ok && exit 0
sleep 4; ok && exit 0
now=$(date +%s); last=$(cat $STAMP 2>/dev/null || echo 0)
[ $(( now - last )) -lt 180 ] && exit 0
echo "$now" > $STAMP
logger -t ollama-front-watchdog "front not answering on :11434 (service up ${since}s) - restarting"
systemctl restart $U
