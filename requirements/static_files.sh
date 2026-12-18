#!/bin/bash
set -e

CURRENT_DIR=$(cd "$(dirname "$0")" && pwd)
BASE_DIR=$(dirname "$CURRENT_DIR")
VERSION=v0.0.1
IP2REGION_VERSION=20261208
GEOLITE_VERSION=20261205

to_files="
  apps/common/utils/ip/geoip/GeoLite2-City_${GEOLITE_VERSION}.mmdb
  apps/common/utils/ip/ip2region/ip2region_v4_${IP2REGION_VERSION}.xdb
  apps/common/utils/ip/ip2region/ip2region_v6_${IP2REGION_VERSION}.xdb
  apps/accounts/automations/check_account/leak_passwords.db
"

if [[ $1 == "root" ]];then
  BASE_DIR="${BASE_DIR}/jumpserver"
fi

verify_checksum() {
  local actual
  if command -v sha256sum >/dev/null 2>&1; then
    actual=$(sha256sum "$1")
  else
    actual=$(shasum -a 256 "$1")
  fi
  [ "${actual%% *}" = "$2" ]
}

for file in $to_files; do
  checksum=""
  filename=$(basename "$file")
  url="https://github.com/jumpserver/static/releases/download/${VERSION}/$filename"
  case "$file" in
    */GeoLite2-City_*.mmdb)
      checksum=1ba57aa5efa7f6b10c8383599388f4ea2488a5306a7e9d98549d8bf2c0bede6c
      url="https://jms-pkg.oss-cn-beijing.aliyuncs.com/ip/geolite2/${GEOLITE_VERSION}/GeoLite2-City.mmdb"
      ;;
    */ip2region_v4_*.xdb)
      checksum=a29fb3e8b204dfdf45b9bc082e12845b5eaac18cd467849d2888baa9fde383c8
      url="https://jms-pkg.oss-cn-beijing.aliyuncs.com/ip/ip2region/${IP2REGION_VERSION}/ip2region_v4.xdb"
      ;;
    */ip2region_v6_*.xdb)
      checksum=1f0be1ffbbc3e4eeef10f354e01355f22f57ec649a496a17fd602539f3d384c1
      url="https://jms-pkg.oss-cn-beijing.aliyuncs.com/ip/ip2region/${IP2REGION_VERSION}/ip2region_v6.xdb"
      ;;
  esac
  if [[ "$1" == "clean" ]];then
    echo "Clean $file"
    file_path="${BASE_DIR}/$file"
    if [ -f "$file_path" ]; then
      rm -f "$file_path"
    fi
    continue
  fi

  # Check if the file already exists
  file_path="${BASE_DIR}/$file"
  if [ -f "$file_path" ] && { [ -z "$checksum" ] || verify_checksum "$file_path" "$checksum"; }; then
    chmod 0644 "$file_path" 2>/dev/null || test -r "$file_path"
    echo "File $file already exists, skipping download."
    continue
  fi

  static_path="$BASE_DIR/data/static/$filename"
  mkdir -p "$(dirname "$file_path")"
  if [[ "$1" == "static" && -f "$static_path" ]] && { [ -z "$checksum" ] || verify_checksum "$static_path" "$checksum"; }; then
    echo "File $file already exists in static path, copy it."
    # Never truncate an inode that may still be mapped by running workers.
    temporary_path=$(mktemp "${file_path}.XXXXXX")
    trap 'rm -f "$temporary_path"' EXIT
    cp "$static_path" "$temporary_path"
    chmod 0644 "$temporary_path"
    mv -f "$temporary_path" "$file_path"
    trap - EXIT
    continue
  fi

  echo "Download $filename to $file_path"
  temporary_path=$(mktemp "${file_path}.XXXXXX")
  trap 'rm -f "$temporary_path"' EXIT
  wget "$url" -O "$temporary_path"
  if [ -n "$checksum" ]; then
    verify_checksum "$temporary_path" "$checksum" || { echo "Checksum mismatch: $url" >&2; exit 1; }
  fi
  chmod 0644 "$temporary_path"
  mv -f "$temporary_path" "$file_path"
  trap - EXIT

  if [[ "$1" == "static" ]];then
    # Copy the file to the static directory
    echo "Copy to static"
    mkdir -p "$(dirname "$static_path")"
    cp -f "$file_path" "$static_path"
    chmod 0644 "$static_path"
  fi
done

