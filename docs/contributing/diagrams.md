# Diagrams

The docs use two kinds of diagram:

- **Mermaid**, written inline in a fenced `mermaid` block in the Markdown page. The browser renders it, so there's nothing to build. Use it for small diagrams.
- **D2**, for larger diagrams where Mermaid's layout gets hard to read, such as nested clusters with many connections or long sequence diagrams. The source is a `.d2` file, and the rendered SVG is committed next to it.

This page covers D2.

## Where the files live

D2 sources and their rendered SVGs live in `docs/assets/diagrams/`:

```text
docs/assets/diagrams/
  infrastructure-inventory-overview.d2    # source, edit this
  infrastructure-inventory-overview.svg   # rendered, commit this too
```

Pages embed the SVG as an image:

```markdown
![Infrastructure inventory overview](../assets/diagrams/infrastructure-inventory-overview.svg)
```

The docs build doesn't render D2. It only publishes the committed SVG, so CI needs no extra tools. That means a `.d2` change does nothing until you regenerate and commit its SVG.

## Install D2

Install the `d2` binary by following the [D2 install guide](https://d2lang.com/tour/install). For example, on macOS:

```bash
brew install d2
```

## Render

From the repository root:

```bash
make docs-diagrams
```

This renders every `.d2` file in `docs/assets/diagrams/` whose SVG is missing or older than its source. It uses the `dagre` layout engine.

If you can't install `d2`, you can render through a [Kroki](https://kroki.io) server instead by setting `KROKI_URL`:

```bash
make docs-diagrams KROKI_URL=https://kroki.example.com
```

Kroki may bundle an older D2 release than the current binary, so stick to D2 features that both support. For example, keep using `shape: sequence_diagram` for sequence diagrams.

## Preview while editing

`d2 --watch` re-renders on every save and opens a live preview in your browser:

```bash
d2 --watch --layout dagre docs/assets/diagrams/infrastructure-inventory-overview.d2 /tmp/preview.svg
```

When you're done, run `make docs-diagrams` so the committed SVG comes from the same command everyone else uses.

## Conventions

- **Commit the `.d2` source and the `.svg` together** in the same commit, so the two never drift apart.
- **Reuse the existing classes for colour.** The diagrams share a small palette: OpenStack services in orange, UnderStack components in green, other open source in blue, data stores as purple cylinders, and external systems in grey. Copy the `classes` block from an existing diagram rather than inventing new colours.
- **Dashed means "not yet implemented".** Use a dashed edge or a dashed shape for parts of the target design that don't exist yet, and say so in the page text.
- **Prefer top-down layouts** (`direction: down`) for anything with more than a handful of nodes. Wide diagrams shrink to an unreadable size on the docs page.
- **Check the rendered SVG** before committing. Look for overlapping labels and edges that cross through unrelated containers.
