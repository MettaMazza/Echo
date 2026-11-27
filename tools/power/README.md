# Keep Echo awake on macOS

The login agent holds a system-idle sleep assertion while an installed Echo web or Discord agent is running. Display sleep and screen locking continue normally. To also recognize a standalone inference service, set `ECHO_PRIMARY_EXECUTABLE` to its absolute executable path at compile time.

Build on the Echo host from this directory. Set `echo_model_binary` to that installation's inference executable.

```sh
echo_power_dir="$HOME/Library/Application Support/Echo/Power"
mkdir -p "$echo_power_dir" "$HOME/Library/LaunchAgents"
clang -O2 "-DECHO_PRIMARY_EXECUTABLE=\"$echo_model_binary\"" echo_awake.c -framework IOKit -framework CoreFoundation -o "$echo_power_dir/echo_awake"
sed "s|@HOME@|$HOME|g" local.echo.awake.plist.in > "$HOME/Library/LaunchAgents/local.echo.awake.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.echo.awake.plist"
```

Run `pmset -g assertions` to see the Echo assertion. The agent releases it when the monitored services stop.
