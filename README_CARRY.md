# Carry sleeve (delta-neutral funding) — σύντομος οδηγός

**Τι κάνει:** αγοράζει spot HYPE (`@107`) και ανοίγει ίσο short στο HYPE perp (1x isolated). Η τιμή αλληλοεξουδετερώνεται,
κρατάμε το funding (παράδειγμα ~10%/έτος, όχι μέτρηση). Fallback: BTC (spot `@142` UBTC / perp BTC).
Χρησιμοποιεί μόνο **αδρανές κεφάλαιο** (equity − reserve $200/50%, max sleeve $150 = $75 spot + $75 margin).
Το κύριο bot (smart_vault_dip) έχει **προτεραιότητα**: αν θέλει να μπει και δεν φτάνει το margin (ή θέλει το ίδιο coin),
το carry κλείνει πρώτα (πώληση spot + buy reduce-only perp) και ξανανοίγει μετά από cooldown 60′.

## ⚠️ Μία χειροκίνητη ενέργεια (μία φορά)
Το API/agent wallet **δεν μπορεί** να υπογράψει `usdClassTransfer` (Perp↔Spot) — μόνο το κύριο wallet.
Γι' αυτό `transfer_mode: "manual"`: στο app.hyperliquid.xyz → Transfer → **Perp → Spot 100 USDC** (στρογγυλό παράδειγμα, όχι πραγματικό υπόλοιπο).
Μετά το bot ανακυκλώνει αυτά τα USDC μόνο του (όταν κλείνει το carry, τα USDC μένουν στο Spot για το επόμενο άνοιγμα,
και μετράνε κανονικά στο equity). Χωρίς αυτή τη μεταφορά το carry απλώς περιμένει (webhook `CARRY_WAITING_SPOT_USDC`).

## Ασφάλεια
- Κλείνει αν funding 7ημ. < 3%/έτος ή αρνητικό· ανοίγει μόνο αν ≥ 5%.
- Drift > 5% → διορθώνει το μεγαλύτερο σκέλος· τιμή +30% → top-up isolated margin (αλλιώς κλείνει).
- Ποτέ ακάλυπτο σκέλος: αν αποτύχει το perp short → πουλάει το spot. Αν αποτύχει η πώληση spot → μένει hedged και ξαναδοκιμάζει.
- Kill-switch 15% → κλείνει και το carry. Daily DD 5% → δεν ανοίγει νέο. `paused.flag` → καμία εντολή (όπως πριν).
- Equity = perp accountValue + spot USDC + spot HYPE/UBTC σε mid (χωρίς διπλομέτρηση).

## Αρχεία
`carry.py` (νέο), `bot.py`, `dashboard_server.py` (πλακίδιο `CARRY_ICON`), `tft_hud.py`, `config.json` (`carry`),
`carry_state.json` / `carry_trades.csv` (δημιουργούνται αυτόματα), `tests/`.
Δοκιμές: `python3 -m unittest discover -s tests -v`
Απενεργοποίηση: `"carry": {"enabled": false}` (κλείνει ομαλά τυχόν ανοιχτό carry). Paper: `"dry_run": true`.
