# Changelog

Quill uses [semantic versions](https://semver.org). The version is in
`src/quill/__init__.py`. Each release is a git tag, `vX.Y.Z`.

## 1.0.0

The first release.

Select text in any app, press `Super+I`, choose an edit, and Quill replaces
the selection in place. `Super+Shift+I` fixes the grammar with no popup.
Edits run on your own machine with Ollama by default. You can also use an
OpenAI-compatible server, OpenRouter, your ChatGPT subscription through the
Codex CLI, or your Claude subscription through Claude Code. The settings
window always says whether your text leaves the computer.

Quill follows your Omarchy theme, puts a pen icon in the bar, and has a
settings window you can use without a mouse.

### Safe paste

- Quill pastes only into the window that the text came from. It checks that
  Hyprland reports that window as active, and that the clipboard reads back
  the result. If the window closed, or focus moved, nothing is pasted. The
  result goes to a private draft file, and Quill tells you.
- At replacement time, Quill refuses to overwrite a clipboard that holds
  something it cannot put back, such as an image. With a PRIMARY selection,
  an empty clipboard is cleared again after the edit. The Copy fallback has
  the clipboard limits listed below.
- After Retry, Escape or a new choice, an answer that arrives late from an
  older request cannot change the newer result or paste.
- Copy and paste keep the active layout's key names, including Dvorak and
  Workman. If Hyprland explicitly reports a missing key name, they fall back
  to conventional physical key positions without repeating an accepted chord.

### Install, update and remove

- A first install works on a machine with no `~/.config/quill`. It used to
  stop at once, with no message.
- Running `./install.sh` again changes no file. It no longer makes a new
  backup of `shell.json` each time.
- The README now explains how to get the code, how to update, and how to
  uninstall. A test runs these steps in a throwaway home folder.

### Checks

- `tests/smoke_nested_hyprland.py` runs the real `quill` in a second Hyprland
  that starts inside your session. It tests an editor, a terminal, a closed
  or unfocused target, an empty or image clipboard, Retry, Escape and
  auto-replace. It uses a local mock model. It does not touch your windows or
  your clipboard.
- `tests/test_install.py` and `tests/test_version.py` are new.

### Known limits

- Quill reads the PRIMARY selection first. It cannot prove that the selection
  came from the focused window.
- A paste that Hyprland accepts is not proof that the app used it.
- Some apps offer no PRIMARY selection. For those, Quill sends a Copy chord
  to read the selection. If the clipboard held an image, or nothing, before
  that, Quill cannot put it back, and the edited text stays on the clipboard.
  Text on the clipboard is put back.
- Real mouse selection, and your own keybindings, are not covered by the
  automatic tests.
