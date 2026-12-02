#!/usr/bin/env bash
# Apply the shared mailbox ACL contract to a new, root-owned stage. No service operations.
set -euo pipefail
umask 077
root=${1:-}
[[ $# == 1 && $EUID == 0 && $root =~ ^/var/lib/pnp-coordination/\.mail-v1-stage-[a-zA-Z0-9-]+$ ]] || {
    echo 'usage: provision.sh /var/lib/pnp-coordination/.mail-v1-stage-NAME (root)' >&2
    exit 2
}
[[ -d $root && ! -L $root && $(stat -c '%u:%a' "$root") == 0:700 ]] || {
    echo 'expected an uninstalled root-owned 0700 stage' >&2
    exit 2
}

roles=(ops lead research laptop)
account() { if [[ $1 == lead ]]; then printf pnp-lead; else printf ace; fi; }

# Before changing access, inspect the entire unpublished tree. Its parent and
# initial 0700 mode exclude concurrently editing users.
mapfile -d '' -t entries < <(find -P "$root" -mindepth 1 -print0)
for path in "${entries[@]}"; do
    suffix=${path#"$root"/}
    if [[ $suffix =~ ^(ops|lead|research|laptop)-to-(ops|lead|research|laptop)(/(messages|acks))?$ &&
          ${BASH_REMATCH[1]} != "${BASH_REMATCH[2]}" && -d $path && ! -L $path ]]; then
        continue
    fi
    if [[ $suffix =~ ^(ops|lead|research|laptop)-to-(ops|lead|research|laptop)/(messages/[a-z0-9][a-z0-9-]{0,63}\.json|acks/[a-z0-9][a-z0-9-]{0,63}\.ack)$ &&
          ${BASH_REMATCH[1]} != "${BASH_REMATCH[2]}" && -f $path && ! -L $path && $(stat -c '%u:%h' "$path") == 0:1 ]]; then
        continue
    fi
    echo 'unexpected entry in the unpublished mailbox stage' >&2
    exit 1
done

for sender in "${roles[@]}"; do
    for recipient in "${roles[@]}"; do
        [[ $sender != "$recipient" ]] || continue
        owner=$(account "$sender")
        reader=$(account "$recipient")
        lane="$root/$sender-to-$recipient"
        mkdir -p -- "$lane/messages" "$lane/acks"
        chown root:root -- "$lane"
        chmod 0700 -- "$lane"
        setfacl -m "u:$owner:--x,u:$reader:--x" -- "$lane"
        chown "$owner:root" -- "$lane/messages"
        chown "$reader" -- "$lane/acks"
        chmod 2700 -- "$lane/messages"
        chmod 0700 -- "$lane/acks"
        if [[ $owner != "$reader" ]]; then
            setfacl -m "u:$reader:r-x,m::r-x,g::---,o::---,d:u::rwx,d:u:$reader:r--,d:m::r--,d:g::---,d:o::---" -- "$lane/messages"
        fi
        for path in "$lane/messages/"*.json; do
            [[ -f $path ]] || continue
            chown "$owner:root" -- "$path"
            chmod 0440 -- "$path"
            if [[ $owner != "$reader" ]]; then setfacl -m "u:$reader:r--" -- "$path"; fi
        done
        for path in "$lane/acks/"*.ack; do
            [[ -f $path ]] || continue
            chown "$reader" -- "$path"
            chmod 0400 -- "$path"
        done
    done
done
# Open traversal only when every lane is provisioned.
setfacl -m u:ace:--x,u:pnp-lead:--x -- "$root"
