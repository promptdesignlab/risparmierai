# RisparmierAI · prototipo

Il motore del canale gira sul Mac Studio, in sottofondo, e costa solo le chiamate a Claude Haiku (circa 2 € al mese).

Come funziona:
- ogni ora controlla le fonti e mette in coda le novità, senza doppioni;
- Claude Haiku scarta quelle deboli e scrive il post, con un "Prompt da provare";
- ti arriva la bozza su Telegram con tre tasti: **Pubblica**, **Riscrivi**, **Scarta**;
- puoi **inoltrare al bot qualsiasi offerta** (da una newsletter, da un sito, da un altro canale): scrive subito la bozza.

## Da fare una volta sola (15 minuti)

1. **Crea il bot.** Su Telegram apri @BotFather, scrivi `/newbot`, dagli un nome (es. RisparmierAI) e un username che finisce con `bot`. Copia il token che ti dà.
2. **Crea la chiave di Claude.** Su console.anthropic.com, con l'account di Prompt Design: API Keys → Create Key. Nella sezione Limits imposta un tetto di spesa mensile (10 € bastano e avanzano).
3. **Compila `impostazioni.env`.** Aprilo con TextEdit, incolla token e chiave dopo il segno `=`, salva.
4. **Avvia.** Doppio clic su `installa.command`. La prima volta il Mac può bloccarlo: tasto destro → Apri → Apri.
5. **Presentati al bot.** Su Telegram scrivi `/start` al tuo bot: ti risponde con il tuo chat id. Incollalo in `impostazioni.env` alla voce `TELEGRAM_ADMIN_CHAT_ID`, salva e rilancia `installa.command`.

Fatto: da qui in avanti parte da solo anche quando riaccendi il Mac.

## Collegare il canale (quando c'è)

Finché `TELEGRAM_CHANNEL_ID` è vuoto, "Pubblica" manda il post solo a te, in prova.
Quando apri il canale: aggiungi il bot come amministratore con il permesso di pubblicare, scrivi `@nomedelcanale` in `TELEGRAM_CHANNEL_ID` e rilancia `installa.command`.

## I file

| File | A cosa serve |
|---|---|
| `installa.command` | Avvia (o riavvia dopo una modifica) |
| `ferma.command` | Spegne il servizio |
| `registro.command` | Mostra cosa sta facendo, in diretta |
| `impostazioni.env` | Chiavi e regolazioni. **Privato: non condividerlo** |
| `fonti.json` | Le fonti controllate ogni ora |
| `registro_link.csv` | I link di affiliazione, uno per tool |
| `risparmierai.py` | Il motore |
| `dati/` | Archivio delle offerte e registro attività |

## Il registro dei link

Quando un'affiliazione viene approvata, apri `registro_link.csv` con TextEdit e incolla il link nella colonna `link_affiliato` della riga del tool. Per Amazon basta il tag, scritto così: `tag=iltuotag-21` (il motore lo aggiunge a ogni link Amazon, con la frase obbligatoria in fondo al post).
Se un'offerta non ha link di affiliazione, la bozza te lo segnala e la puoi pubblicare lo stesso.

## Comandi del bot

- `/stato` — quante offerte in coda, bozze, pubblicate, scartate
- `/raccogli` — controlla subito le fonti, senza aspettare l'ora

## Cosa non fa ancora

- **Grafiche**: per ora i post sono solo testo (con l'anteprima del link di Telegram).
- **Newsletter in Gmail**: per ora si inoltrano a mano al bot le offerte che ti interessano.
- **Prezzi Amazon (Keepa)** e **conteggio dei clic**: arrivano nella fase successiva.
