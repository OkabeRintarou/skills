---
name: show-me
description: Explain the current topic with small terminal diagrams, code sketches, or focused HTML views that work over SSH.
disable-model-invocation: true
---

# Show me

Start with the visual. Pick the smallest view that makes the point clear and place it next to the short text it supports. Keep only the labels, steps, states, and boundaries the user needs to understand the point or decide between options.

## Terminal views

Prefer plain text in chat: use ASCII arrows and boxes or Unicode box drawing and trees. Use Mermaid in chat only when the user asks for Mermaid source. Put diagrams that need rendering in an HTML view.

- **Logic or algorithms:** Use pseudocode to show the decision and what happens next.

  ```text
  on save
    if draft is unchanged → return
    write draft → refresh preview
  ```

- **Runtime flow:** Use a call tree for nesting and order, or arrows for interactions between processes.

  ```text
  publishDraft
  ├── validateDraft
  ├── saveRevision
  └── notifySubscribers
  ```

- **UI structure:** Use a component tree. Include state owners and module boundaries where they explain the behavior.

  ```text
  SettingsPage [owns draft settings]
  ├── AccountForm [account module]
  └── SaveBar [shared UI]
  ```

- **File layout:** Use a shallow tree and annotate each relevant path with its responsibility.

  ```text
  src/
  ├── cli.py        # reads arguments
  └── preview.py    # builds the preview
  ```

- **Changes to an existing shape:** Use a diff of the relevant component tree, file tree, call tree, or control flow. Preserve enough context to show where the change goes.

  ```diff
   publishDraft
     validateDraft
  +  saveRevision
     notifySubscribers
  ```

Show the whole block when most of it is new, when omissions would hide ownership or order, or when the user needs something they can copy.

## HTML views

Use one focused HTML view for a rendered diagram, UI mockup, state comparison, or concept that needs more room. Use real labels and data and make it readable on narrow and wide screens. Match product colors, typography, spacing, and components for UI topics; use neutral styling for CLI, backend, and systems topics.

1. Use `show-me-open` on `PATH` if available; otherwise invoke `<skill-dir>/scripts/show-me-open.py` using the loaded skill's directory. Run `show-me-open` outside any agent sandbox, since sandboxed shells may isolate loopback or reap daemons.
2. Run `show-me-open --dir` and write **one self-contained HTML file** there named `show-me-<short-description>.html`. Keep it out of the user's repository and inline its styles, scripts, and assets, except for the Mermaid CDN import when needed. Use `<meta charset="utf-8">`.
3. Run `show-me-open <file>` and relay its printed URL and instructions verbatim. If a local browser opens, report what the helper printed.

The helper creates a private cache directory by default. If `SHOW_ME_DIR` points to an existing directory, it must be private and owned by the current user (mode `0700`).

Over SSH the server listens on loopback by default, so the user needs the printed `ssh -L` tunnel. If the user sets `SHOW_ME_BIND=ssh` (the address of the current SSH connection) or `SHOW_ME_BIND=<ip>`, the printed URL opens directly in their browser with no tunnel; anyone on that network who has the link can view it. `SHOW_ME_BIND`, `SHOW_ME_PORT` and `SHOW_ME_IDLE_SEC` can also be set as `KEY=VALUE` lines in `${XDG_CONFIG_HOME:-~/.config}/show-me/config` (the environment wins), which works even when the agent was started without the user's shell profile. If the helper says the directory is served on another address or port, run `show-me-open --stop` and retry.

For Mermaid, put the diagram text in a visible `<pre class="mermaid">`. HTML-escape `&`, `<`, and `>` as `&amp;`, `&lt;`, and `&gt;` inside the block. Use this pinned ESM import; if the CDN is unreachable, the diagram source stays readable in the page.

```html
<pre class="mermaid">
flowchart LR
  Client --&gt; Service --&gt; Store
</pre>
<script type="module">
  import mermaid from 'https://cdn.jsdelivr.net/npm/mermaid@11.12.2/dist/mermaid.esm.min.mjs';
  mermaid.initialize({ startOnLoad: true });
</script>
```

Adapted from [HumanLayer's show-me skill](https://github.com/humanlayer/skills/blob/4d69d20f6e9b/plugins/show-me/skills/show-me/SKILL.md), copyright © 2026 HumanLayer, under the [MIT License](LICENSE).
