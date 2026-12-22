Beschriftetes Eingabefeld oder Auswahl mit optionalem Hinweis oder Fehler.

**Aufbau:** `.g-field` umschließt `<label>`, dann `.g-input` oder `.g-select`, darunter `.g-hint` (Hilfe, `ink-muted`) oder `.g-error` (Fehler, `danger`). Codes bekommen zusätzlich `.g-code-input` (JetBrains Mono).

**Der Nutzer liefert:** Label (Substantiv, kein Doppelpunkt), `id`/`for`, bei Fehlern `aria-invalid="true"` und `aria-describedby` auf den Fehlertext.

**Fehlertexte** sagen, was zu tun ist: „Jahreszahl mit vier Ziffern eingeben, z. B. 2019.“ Kein „Ungültige Eingabe“.

**Nicht:** Platzhalter statt Label; Rahmenfarbe als einzige Fehleranzeige.
