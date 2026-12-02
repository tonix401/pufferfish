# Notes: pufferfish as a knowledge base

A note list holds Markdown notes addressed by path, like an Obsidian vault: `reference/Homelab Backups.md`.
Agents read and change them with file-style tools; people use the dashboard's *Notes* page and editor.
Every version is kept. A folder of `.md` files can be imported and exported without loss.

## Set up

```
space_create(name="knowledge", type="note_list", description="Tom's knowledge base")
```

Or use the dashboard: *Lists → New list or board → Notes*. The `note_*` tools use `#knowledge` when no `space` is
given (`serve --notes-space` / `PUFFERFISH_NOTES_SPACE`).

## Tools

| tool | what it does |
|---|---|
| `note_view(path="")` | `""` or `"folder/"` lists the subfolders (with note counts) and the notes (title, size, updated). `"a/b.md"` (`.md` optional) returns the content and version. `start_line`/`end_line` read part of a long note; `version` reads an older one. An unknown path fails with suggestions. |
| `note_write(path, content)` | creates a note. Replacing an existing one needs `expected_version`; otherwise it fails with CONFLICT and names the version. |
| `note_edit(path, old_str, new_str)` | replaces the one occurrence of `old_str`. Zero or several occurrences fail with a hint. `old_str=""` appends (log lines). |
| `note_move(path, new_path)` | renames or moves a note and rewrites `[[links]]` to it in other notes (`[[Old]]`, `[[Old\|alias]]`, `[[Old#heading]]`, `[[folder/Old]]`; code is left alone). |
| `note_delete(path)` | archives the note. It disappears from listings and search, and the dashboard can restore it. |
| `note_history(path)` | lists versions, newest first, with who wrote each one and when. |

`search_items` finds notes by topic (words and meaning), `item_links` lists links and backlinks, `item_related`
lists similar notes, and `kb_report` reports dangling links and orphans. The note tools reuse the item machinery
(validation, versions, audit, private lists, the search index), so the item tools still work on notes too.

Content is the whole file, frontmatter included. The title is the file name unless one is given.

## Why this shape

See `DESIGN.md`, "Notes and editing". In short: agents know file tools (paths, view, str_replace) better than
ids plus JSON bodies. Small edits are cheap: appending a line to a 14 KB log costs one line, not a read and a resend
of 14 KB. Paths and folders carry meaning that agents use to orient themselves.

## Import and export

```
PUFFERFISH_KEY=... pufferfish notes --url https://host/mcp import ~/vault --exclude skills/ [--delete] [--dry-run]
PUFFERFISH_KEY=... pufferfish notes --url https://host/mcp export ~/backup
```

Import is an upsert by path. New files are created, changed files replace the note (with its version, so a note
edited in the meantime fails and is reported instead of being overwritten), and unchanged files are skipped.
Dot folders (`.git`, `.obsidian`, `.claude`) are skipped. `--delete` archives notes whose file is gone.

Export writes every note to `DIR/<path>`. Committing the export to git on a schedule gives a plain-file backup that
Obsidian can open. Measured on a 111-note vault: export followed by `cmp` against the originals showed 0 differences.

## Dashboard

- **Notes** page: pick a note list, browse the folder tree (open folders are remembered), filter by path or title, and
  create a new note. Deleted notes can be restored.
- **Note page**: rendered Markdown with working links, backlinks and related notes. *Edit* opens the editor: path,
  title, a Markdown text area (Ctrl+S saves, Tab indents) and a preview. Changing the path moves the note and fixes
  links. *Delete* archives it.
- **Versions** (every item): who wrote each version and when, a line diff against the version before, and *Restore*.
  Restoring writes a new version, so nothing is lost.
