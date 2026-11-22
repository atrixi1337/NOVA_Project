# Safe .env loader (source this, then: nova_load_env ./.env)
# Exports ONLY well-formed NAME=value lines. It never executes the file, so a
# stray bare token (or any junk line) is ignored instead of being run as a
# command - which is what used to echo secrets to the terminal / logs.
nova_load_env() {
  local f="${1:-.env}" line name val
  [ -f "$f" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      [A-Za-z_]*=*)
        name="${line%%=*}"; val="${line#*=}"
        case "$name" in *[!A-Za-z0-9_]*) continue ;; esac
        val="${val%\"}"; val="${val#\"}"; val="${val%\'}"; val="${val#\'}"
        export "$name=$val" ;;
    esac
  done < "$f"
}
