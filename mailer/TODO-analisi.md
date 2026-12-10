# To-do: attivare le Analisi e gli UTM di emailFlash

App: https://mailer.danielealesi.com (deploy su Coolify già fatto)

---

## 1. Controllare l'indirizzo pubblico (2 minuti)

- [ ] Entra nell'app → **Impostazioni → Generale**.
- [ ] Verifica che *Indirizzo pubblico dell'app* sia `https://mailer.danielealesi.com`.
  Su Coolify c'è già la variabile `MAILER_PUBLIC_URL`; se il campo è vuoto va bene lo stesso, vale la variabile.
- [ ] Apri la scheda **Analisi**: se compare il riquadro "Tracciamento non attivo", l'indirizzo non è impostato. Scrivilo nel campo e premi Salva.

Senza indirizzo pubblico le email partono normalmente, ma **senza** il tracciamento di aperture e click.

---

## 2. Collegare il webhook su Resend (consegne, bounce, spam)

Serve per sapere chi ha ricevuto l'email, chi è rimbalzato e chi l'ha segnalata come spam.
Aperture e click li traccia già l'app da sola: questo passaggio aggiunge gli altri eventi.

**Copia l'URL del webhook dall'app**
- [ ] Nell'app: **Impostazioni → Fornitori** → apri il fornitore Resend → **Opzioni avanzate**.
- [ ] Copia il campo *URL webhook per gli eventi* (lo trovi anche in **Analisi → Come funziona il tracciamento**).
  Ha questa forma: `https://mailer.danielealesi.com/w/<numero>.<codice>`. È personale: non condividerlo.

**Crea il webhook su Resend**
- [ ] Vai su https://resend.com → menu **Webhooks** → **Add Webhook**.
- [ ] *Endpoint URL*: incolla l'URL copiato.
- [ ] *Events*: seleziona
  - [ ] `email.delivered`
  - [ ] `email.bounced`
  - [ ] `email.complained`
  - (`email.opened` e `email.clicked`: **non** servono, vedi il punto 3)
- [ ] Salva.

**Proteggi il webhook con la firma (consigliato)**
- [ ] Su Resend apri il webhook appena creato e copia il **Signing Secret** (inizia con `whsec_`).
- [ ] Nell'app: **Impostazioni → Fornitori → Resend → Opzioni avanzate** → incollalo in
  *Signing secret del webhook* → **Salva**.
  Da quel momento l'app accetta solo eventi firmati davvero da Resend.

---

## 3. Lasciare SPENTO il tracciamento di Resend

- [ ] Su Resend: **Domains** → il tuo dominio → controlla che **Open tracking** e **Click tracking** siano **disattivati**.

Perché: l'app inserisce già il suo pixel e i suoi link tracciati. Se li attivi anche su Resend, i link vengono
"avvolti" due volte e aperture/click verrebbero contati doppi (una volta dall'app, una da Resend).

---

## 4. Se usi anche Telnyx (facoltativo)

- [ ] Copia l'URL webhook del fornitore Telnyx dall'app (stesso percorso del punto 2: ogni fornitore ha il suo URL).
- [ ] Nel portale Telnyx, sezione Email → il tuo dominio di invio → **Webhooks**: aggiungi l'URL e attiva gli
  eventi di consegna, bounce e spam/complaint.
- Nota: l'Email API di Telnyx è in beta su invito; per Telnyx l'app non verifica la firma, la protezione è l'URL segreto.

Con un fornitore **SMTP** non c'è webhook: funzionano solo aperture e click dell'app.

---

## 5. Fare una prova vera

Attenzione: il pulsante **Invia prova** dell'editor **non** viene tracciato (non è legato a un contatto).
Per provare serve una piccola campagna vera.

- [ ] Crea una lista "Test" con solo il tuo indirizzo (Liste → +).
- [ ] Crea una campagna verso la lista "Test", con almeno un link `https://…` nel testo.
- [ ] Controlla che sia spuntata **"Traccia aperture e click per ogni contatto"**.
- [ ] Inviala, poi apri l'email **con le immagini attive** e clicca il link.
- [ ] Vai in **Analisi** → la campagna: devono comparire 1 consegnata, 1 apertura e 1 click, e il link nei "Link cliccati".
- [ ] Apri il tuo contatto (da Contatti, o cliccandolo nei destinatari): in fondo c'è la sezione **Attività email**.

Se la consegna non compare: su Resend apri il webhook → scheda dei tentativi di invio e guarda la risposta.
- `401`: il signing secret incollato nell'app non è quello giusto.
- `404`: l'URL è stato copiato male.
- `{"matched": 0, "ignored": 1}`: l'evento è arrivato ma riguarda un'email inviata prima di questa versione, o un "Invia prova".

---

## 6. Mettere il CODICE nei link (UTM) — una volta sola

Serve a Google Analytics per sapere da quale campagna, e da quale codice, arriva ogni visita.

- [ ] Apri una campagna (o creane una nuova).
- [ ] Controlla che sia spuntata **"Aggiungi i parametri UTM ai link"**.
- [ ] Nella casella **Contenuto (utm_content)** scrivi `{{CODICE}}`.
- [ ] Salva.

Da qui in poi ogni nuova campagna parte già con `{{CODICE}}`: non serve riscriverlo.

**Controllo nell'app**
- [ ] Sotto l'anteprima apri **"Link con UTM per questo contatto"**.
- [ ] Devi vedere qualcosa come
  `…?utm_source=newsletter&utm_medium=email&utm_campaign=nome-campagna&utm_content=AG-007`
- [ ] Con le frecce ‹ › dell'anteprima passa a un altro contatto: il codice deve cambiare.

**Facoltativo**
- [ ] Se vuoi gli UTM solo sui link del tuo sito, scrivi il dominio in **"Solo per i link di questi domini"** (es. `tuosito.it`).

**Controllo su Google Analytics (dopo il primo invio vero)**
- [ ] Clicca un link della campagna di prova (punto 5).
- [ ] In Google Analytics apri **Rapporti → Tempo reale**: la visita deve comparire con la campagna.
- [ ] Il giorno dopo: **Rapporti → Acquisizione → Acquisizione traffico**, poi cambia la dimensione in
  *Sessione - campagna*. Per vedere i codici, aggiungi la dimensione del **contenuto manuale** (`utm_content`).
  (I nomi esatti dei menu possono cambiare un po'.)

**Da non fare**
- Non mettere email o nomi negli UTM: Google Analytics non li ammette. Il CODICE va bene.
- Non spuntare la casella sulle campagne già inviate: non cambia niente, quelle email sono già partite.

---

## Da sapere

- Le campagne inviate **prima** di questo aggiornamento non hanno dati di apertura/click.
- Le aperture sono una **stima**: Apple Mail scarica le immagini da sola (ne conta di più), Outlook o Gmail con
  immagini bloccate no (ne conta di meno). I click sono più affidabili, ma i filtri antivirus aziendali a volte
  cliccano i link da soli.
- Un **bounce definitivo** o una **segnalazione spam** mettono il contatto in stato `bounced` / `complained`:
  non riceverà più email. Lo vedi nella scheda del contatto.
- In **Analisi → campagna → Destinatari** puoi filtrare (hanno aperto, hanno cliccato, non hanno aperto, hanno
  cliccato un certo link), esportare in CSV o premere **➕ In una lista** per rimandare un'email solo a quel gruppo.
