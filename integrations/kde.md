# KDE Plasma

GUI: System Settings → Keyboard → Shortcuts → **Add New → Command or Script…**
Command: `afd toggle`, then assign the **Scroll Lock** key.

Or install the bundled desktop entry and bind it:

```sh
install -Dm644 integrations/afd-toggle.desktop ~/.local/share/applications/afd-toggle.desktop
```

Then in System Settings → Keyboard → Shortcuts, find **AFD toggle** and assign **Scroll Lock**.
