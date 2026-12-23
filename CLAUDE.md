# statista – Hinweise für Claude

- Oberfläche, Doku und Commit-Texte sind deutsch.
- Tests: `uv run pytest`, Lint: `uvx ruff check --select F,E9 src tests`.

## Design System „Glut“

Die Web-Oberfläche (`src/statista/web`) folgt dem Design System **Glut**.

- Regeln, Farben, Schrift, Diagramme: `design/glut/README.md`, Komponenten: `design/glut/components/*/README.md`.
- Werte stehen in `design/glut/tokens.json`. In der App gelten sie über `src/statista/web/static/glut.css`;
  neue Styles nutzen nur deren Variablen (`var(--brand)`, `var(--space-4)` …), keine eigenen Hex-Werte.
- Ändert sich ein Token, beide Stellen anpassen: `design/glut/tokens.json` und `static/glut.css`.
- Orange (`--brand`) ist Signal, keine Fläche: ein Hauptbutton pro Ansicht, der Glutpunkt markiert den einen Live-Wert.
- Statusfarben (`--success`, `--warning`, `--danger`) nur für Zustände, nie als Diagrammreihe.
- Diagrammreihen in fester Reihenfolge `--chart-1` … `--chart-4`, Texte immer in `--ink`/`--ink-muted`.
- Schriften liegen lokal unter `static/fonts` (SIL OFL 1.1); keine Schriften von Google oder anderen CDNs nachladen.
- `design/glut` ist die Kopie des Artefakts; dessen `components/bundle.css` lädt Google Fonts nur für die Vorschauen.
- Vorlage in Claude: Artefakt „Glut“ (Design System), https://claude.ai/artifact/826122S9WYaGmtHtEyRk8m
