#!/bin/sh
set -eu
APP_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
"$APP_ROOT/applypilot" init
"$APP_ROOT/applypilot" doctor
printf '\nPress Enter to close. '
read -r reply
