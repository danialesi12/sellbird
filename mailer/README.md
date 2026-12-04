# Mailer

Piccola app web per inviare email ai contatti di un database locale tramite **Resend**, **Telnyx**, **MailSenpai** (SMTP Senpai) o qualsiasi server **SMTP**. Funziona da browser su computer e si installa come app (PWA) sul telefono.

- **Contatti**: import da CSV (anche `.csv.gz`), ricerca, modifica, export.
- **Campi**: ogni colonna del CSV diventa un campo; se ne possono creare altri. Ogni campo è un merge tag.
- **Segmenti**: filtri su qualsiasi campo, con gruppi E/O annidati.
- **Merge tag**: valori personalizzati, valori di riserva, blocchi condizionali, link di disiscrizione.
- **Campagne**: anteprima per contatto, email di prova, invio in background con ritmo e limite giornaliero, pausa, ripresa (anche con un altro fornitore), nuovo tentativo delle fallite.

## Avvio

```bash
cd mailer
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
```

```bash
python -m mailer
```

Poi apri http://127.0.0.1:8025. I dati stanno in `mailer/data/mailer.db` (SQLite, escluso da git).

Importare un file grande da terminale (più veloce che dal browser):

```bash
python -m mailer --import list-subscribers.csv.gz
```

## Sul telefono (PWA)

Per installarla sul telefono l'app deve essere raggiungibile in **HTTPS** (requisito dei browser per le PWA). Ad esempio su un server o dietro un tunnel, con una password:

```bash
MAILER_PASSWORD='una-password-lunga' python -m mailer --host 0.0.0.0 --port 8025
```

Apri l'indirizzo HTTPS dal telefono e scegli **Aggiungi a schermata Home** (iPhone, Safari) o **Installa app** (Android, Chrome). Senza `MAILER_PASSWORD` l'app non ha login: in quel caso lasciala su `127.0.0.1`.

## Fornitori

In **Impostazioni → Fornitori**. Il mittente deve essere su un dominio verificato presso il fornitore.

| Fornitore | Cosa serve | Endpoint |
|---|---|---|
| Resend | API key `re_…` | `POST https://api.resend.com/emails` |
| Telnyx | API key | `POST https://api.telnyx.com/v2/email_messages` (opzione *sandbox* per provare senza consegnare) |
| MailSenpai | API key `msp_…` | `POST https://app.mailsenpai.com/relay/v1/send` |
| SMTP | host, porta, utente, password | es. `relay.mailsenpai.com:2525` STARTTLS |

Ogni email parte singolarmente con una chiave di idempotenza, l'intestazione `List-Unsubscribe` (e `List-Unsubscribe-Post` one-click se l'indirizzo pubblico è HTTPS) e, se manca la versione testo, una versione testo generata dall'HTML.

- **Email al secondo** e **massimo al giorno** sono nelle opzioni avanzate. Telnyx, ad esempio, applica limiti giornalieri per account e per dominio nuovo; il piano gratuito di MailSenpai invia al massimo 30 email l'ora.
- Errori di chiave o di dominio (401/403) e limiti esauriti **mettono in pausa** la campagna con il motivo; errori temporanei (429, 5xx, rete) vengono riprovati fino a 3 volte.
- Se un fornitore cambia formato, nelle opzioni avanzate puoi scrivere il **corpo della richiesta JSON** con i segnaposto `{{from}}`, `{{from_email}}`, `{{from_name}}`, `{{to}}`, `{{subject}}`, `{{html}}`, `{{text}}`, `{{reply_to}}`, `{{headers}}`.

## Merge tag

| Scrivi | Ottieni |
|---|---|
| `{{FNAME}}` | il valore del campo |
| `{{FNAME\|Gentile cliente}}` | “Gentile cliente” se il campo è vuoto |
| `{{FNAME:title}}` | Iniziali Maiuscole (anche `upper`, `lower`, `capitalize`, `trim`) |
| `{{#if BENEFICIO}}…{{else}}…{{/if}}` | il blocco solo se il campo ha un valore |
| `{{#if LINGUA = it}}Ciao{{else}}Hello{{/if}}` | confronto con un valore (anche `!=`) |
| `{{UNSUBSCRIBE_URL}}` | link personale di disiscrizione |
| `{{TODAY}}`, `{{CAMPAIGN_NAME}}` | data di oggi, nome della campagna |

Nell'HTML i valori vengono sempre resi sicuri (escape). Una campagna con un merge tag inesistente non parte.

Se scrivi il messaggio senza tag HTML, ogni riga vuota diventa un nuovo paragrafo.

## Segmenti

Operatori: è uguale / diverso, contiene / non contiene, inizia / finisce con, è uno di (lista separata da virgole), è vuoto / non è vuoto, maggiore / minore (numeri), prima / dopo (date `AAAA-MM-GG`), espressione regolare. Confronti di testo senza distinzione tra maiuscole e minuscole. Le condizioni si raggruppano con **tutte** (E) o **almeno una** (O), anche annidate.

## Disiscrizioni e contatti esclusi

I contatti con stato `unsubscribed`, `blacklisted`, `bounced` o `complained` **non ricevono mai** email, qualunque sia il segmento, e un nuovo import non li riattiva. Se il fornitore trattiene un indirizzo (ad esempio perché è nella sua lista di soppressione) l'invio viene segnato come *saltato*.

Il link `{{UNSUBSCRIBE_URL}}` punta a `<indirizzo pubblico>/u/…` (impostalo in **Impostazioni → Generale**): funziona solo se l'app è raggiungibile da Internet a quell'indirizzo. In alternativa usa nel testo un tuo link di disiscrizione e aggiorna lo stato dei contatti a mano (Contatti → ⋯ → Cambia un campo).

## Test

```bash
pip install pytest && python -m pytest tests
```
