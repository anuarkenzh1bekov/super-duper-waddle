#!/bin/sh
# One dump of the database a day. A dump counts only after it was restored into a scratch database of the same server
# and the tables and the migrations were found there. A failed attempt keeps the older dumps and makes `check` red.
#   backup.sh                      repeat forever (the service in docker-compose.yml): one attempt a day
#   backup.sh once                 one attempt now
#   backup.sh check                good dump of the last day, and the last attempt did not fail (the health check)
#   backup.sh restore FILE DB      restore FILE into the new database DB (it must not exist yet); the roles must exist
# With AF_BACKUP_PASSPHRASE the dump is encrypted before it reaches the disk, so the plain dump never does. Without it the
# files are pg_restore dumps. Keep the passphrase outside the backups: without it an encrypted dump cannot be restored.
set -u
# a failed pg_dump in the pipe to openssl fails the attempt; a shell without pipefail is caught by the restore check
(set -o pipefail) 2>/dev/null && set -o pipefail
dir=${BACKUP_DIR:-/backups}
keep_days=${BACKUP_KEEP_DAYS:-30}
data_dir=${BACKUP_DATA_DIR:-/pgdata}  # the volume of the database, only to see how much space is left on it
scratch=actionflow_backup_check
attempt_file="$dir/.last-attempt"  # seconds since 1970 of the last attempt
result_file="$dir/.last-result"    # "ok <seconds>" or "failed <seconds>"
day=86400

# what is written below goes to people who read `docker compose logs backup`
failed() {
  echo "backup FAILED: $1" >&2
  echo "failed $(date +%s)" > "$result_file"
  return 1
}

fresh() { find "$dir" \( -name 'actionflow-*.dump' -o -name 'actionflow-*.dump.enc' \) -mmin "-$1" | grep -q .; }

encrypted() { [ -n "${AF_BACKUP_PASSPHRASE:-}" ]; }

# Removes the dumps that are too old, but never the newest one. Also before a new dump: on a full disk nothing would ever
# be removed otherwise, because the new dump cannot be written.
expire() {
  [ "$keep_days" -ge 1 ] || return 0
  newest=$(ls -t "$dir"/actionflow-*.dump "$dir"/actionflow-*.dump.enc 2>/dev/null | head -n 1)
  find "$dir" \( -name 'actionflow-*.dump' -o -name 'actionflow-*.dump.enc' \) -mmin "+$((keep_days * 1440))" \
    ! -path "$newest" -print -exec rm -f {} \;
}

# The restore check puts a second copy of the database on the disk of the live one, which must not run full because of it.
enough_space() {
  [ -d "$data_dir" ] || return 0
  need=$(psql -X -At -c "select pg_database_size(current_database()) * 3 / 2 / 1024") || return 0  # pg_dump will say why
  have=$(df -Pk "$data_dir" | awk 'NR == 2 {print $4}')
  [ "$have" -ge "$need" ]
}

# the dump goes to file $1; with a passphrase it is encrypted on the way
write_dump() {
  if encrypted; then
    pg_dump --format=custom | openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt -pass env:AF_BACKUP_PASSPHRASE -out "$1"
  else
    pg_dump --format=custom --file="$1"
  fi
}

# restores file $1 into database $2; a name ending in .enc (or .enc.part) is decrypted on the way
restore_into() {
  case $1 in
    *.enc | *.enc.part)
      openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -pass env:AF_BACKUP_PASSPHRASE -in "$1" |
        pg_restore --exit-on-error --dbname="$2" ;;
    *) pg_restore --exit-on-error --dbname="$2" "$1" ;;
  esac
}

tables() {
  psql -X -At -d "$1" -c "select table_schema || '.' || table_name from information_schema.tables
    where table_schema not in ('pg_catalog', 'information_schema') and table_type = 'BASE TABLE' order by 1"
}

# the scratch database has the same tables as the live one, and the migrations were recorded there
same_tables() {
  live=$(tables "$PGDATABASE") && got=$(tables "$1") && [ -n "$got" ] && [ "$live" = "$got" ] || return 1
  counts=$(psql -X -At -F ' ' -d "$1" -c "select (select count(*) from public.af_schema_migrations),
    (select count(*) from core.match), (select count(*) from perception.run)") || return 1
  migrations=${counts%% *}
  [ "$migrations" -gt 0 ]
}

# 0 when file $1 restores completely; the scratch database is removed in any case
verify() {
  status=1
  dropdb --if-exists --maintenance-db=postgres "$scratch" >/dev/null 2>&1
  if createdb --maintenance-db=postgres "$scratch" && restore_into "$1" "$scratch" && same_tables "$scratch"; then
    status=0
  fi
  dropdb --if-exists --maintenance-db=postgres "$scratch" >/dev/null 2>&1
  return $status
}

dump() {
  rm -f "$dir"/*.part
  if encrypted && [ "${#AF_BACKUP_PASSPHRASE}" -lt 16 ]; then
    failed "AF_BACKUP_PASSPHRASE has fewer than 16 characters; a value with a \$ needs single quotes in .env"
    return 1
  fi
  if ! enough_space; then
    failed "the disk of the database has $((have / 1024)) MB left, the restore check needs $((need / 1024)) MB"
    return 1
  fi
  expire
  ext=dump
  encrypted && ext=dump.enc
  name="$dir/actionflow-$(date -u +%Y%m%dT%H%M%SZ).$ext"
  if ! write_dump "$name.part"; then
    # no attempt is recorded: the loop tries again in a few minutes, the database may be back by then
    rm -f "$name.part"
    failed "pg_dump did not finish, it is tried again soon"
    return 1
  fi
  if verify "$name.part" && mv "$name.part" "$name"; then
    date +%s > "$attempt_file"
    echo "backup verified and written: $name ($(stat -c %s "$name") bytes); rows of migrations, core.match,"\
      "perception.run in the restored copy: $counts"
    echo "ok $(date +%s)" > "$result_file"
    expire
  else
    rm -f "$name.part"
    date +%s > "$attempt_file"  # the attempt is over: the next one is due in a day, as after a success
    failed "the restore check did not pass; the older dumps are kept"
    return 1
  fi
}

# One attempt at a time: a second one (`once` by hand while the service is at work) would remove the files and the scratch
# database of the first. A folder that knows no locks (exit code other than 75) is used without one.
locked_dump() {
  mkdir -p "$dir" || return 1
  (
    flock -w 1800 -E 75 9
    if [ $? -eq 75 ]; then echo "another backup has been running for 30 minutes, nothing was done" >&2; exit 1; fi
    dump
  ) 9> "$dir/.lock"
}

check() {
  case $(cat "$result_file" 2>/dev/null) in
    ok\ *) ;;
    *) echo "the last backup attempt failed or has not run" >&2; return 1 ;;
  esac
  fresh 1560 || { echo "no verified dump of the last 26 hours" >&2; return 1; }
}

case "${1:-}" in
  once) locked_dump ;;
  check) check ;;
  restore)
    file=${2:?usage: backup.sh restore FILE DATABASE}
    target=${3:?usage: backup.sh restore FILE DATABASE}
    createdb --maintenance-db=postgres "$target" || exit 1
    if restore_into "$file" "$target"; then
      echo "restored into $target"
    else
      echo "restore FAILED, $target is kept for inspection; drop it when it is not needed" >&2
      exit 1
    fi ;;
  *)
    trap 'exit 0' TERM INT
    while :; do
      # one attempt a day, also after a failed one: a broken backup is not retried every few minutes
      now=$(date +%s)
      last=$(cat "$attempt_file" 2>/dev/null)
      case $last in *[!0-9]* | '') last=0 ;; esac
      if [ $((now - last)) -ge $day ]; then locked_dump || true; fi
      sleep 600 &
      wait $!
    done ;;
esac
