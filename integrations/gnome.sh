#!/usr/bin/env bash
# GNOME: create a custom shortcut "AFD toggle" on Scroll Lock.
# Review before running; it appends to your existing custom keybindings.
set -euo pipefail
base=/org/gnome/settings-daemon/plugins/media-keys
path=$base/custom-keybindings/afd/
list=$(gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings)
if [[ $list != *"'$path'"* ]]; then
  if [[ $list == "@as []" || $list == "[]" ]]; then list="['$path']"; else list="${list%]}, '$path']"; fi
  gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings "$list"
fi
schema=org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$path
gsettings set "$schema" name 'AFD toggle'
gsettings set "$schema" command 'afd toggle'
gsettings set "$schema" binding 'Scroll_Lock'
echo "GNOME shortcut set: Scroll Lock -> afd toggle"
