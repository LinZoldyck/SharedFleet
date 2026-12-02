# SharedFleet

Application de gestion pour loueurs de véhicules en autopartage : locations Getaround **et** locations
directes au même endroit, contrats automatiques, parcours client sans remise de clés, assistant de
messagerie, contraventions, facturation et tableau de bord. Conçue pour tourner sur un Raspberry Pi.

## Ce que fait la v1

| Besoin | Dans l'application |
|---|---|
| Comptes, rôles, authentification | Une société = un espace isolé. Rôles Administrateur / Gestionnaire / Lecture seule. |
| Contrat de location hors plateforme | PDF généré à la création de la location : logo en en-tête, conditions générales modifiables, photos **avant** et **après**. |
| Parcours client sans contact | Code à 6 chiffres envoyé par **SMS et / ou e-mail** 30 min avant le départ → code du Master Lock → état des lieux **guidé** (une case illustrée par prise de vue : 4 angles 3/4 et tableau de bord obligatoires, face, arrière, rétroviseurs, sièges, chargement recommandés), km, carburant → même chemin au retour, avec le décompte km / carburant. |
| Assistant de messagerie Getaround | Claude répond aux questions simples et vous transmet tout ce qui relève d'une décision. Mode brouillon ou automatique. |
| Contraventions | Avis déposés dans un dossier (ou depuis le navigateur) → lecture → rapprochement avec la location Getaround ou directe et son conducteur. |
| Désignation du conducteur | Extension Chrome qui remplit les champs à chaque étape ; captcha et validation restent manuels. FPS traités à part (paiement + refacturation). |
| Factures | Pennylane (API v2) ou PDF local. Architecture à « fournisseurs » pour brancher d'autres outils. |
| Pilotage | CA par canal, coûts fixes (détaillés par véhicule : loyer, assurance, stationnement, boîtier, provisions…) et variables, marge, taux d'occupation, rentabilité par véhicule avec la part de chacun dans le total, répartition des coûts en %, planning 14 jours navigable dans le passé et le futur. |

## Installation sur le Raspberry Pi

Prérequis : Raspberry Pi OS **64 bits** et Docker (`curl -fsSL https://get.docker.com | sh`).

```bash
git clone https://github.com/LinZoldyck/SharedFleet.git && cd SharedFleet
```

```bash
cp .env.example .env
```

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Collez la valeur obtenue dans `SECRET_KEY` du fichier `.env`, réglez `BASE_URL` (adresse à laquelle vos
clients ouvriront l'application), puis :

```bash
docker compose up -d --build
```

Ouvrez `http://<adresse-du-raspberry>:8000` : la première visite crée le compte administrateur.
Passez ensuite `ALLOW_SIGNUP=false` dans `.env` si vous ne voulez pas d'autres sociétés.

Pour essayer avec des données fictives (3 véhicules, 12 mois d'activité) :

```bash
docker compose exec -u sharedfleet sharedfleet python -m app.seed
```

Identifiants de démonstration : `demo@sharedfleet.local` / `demonstration`.

Sans Docker : `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`, puis le service
systemd fourni dans `deploy/sharedfleet.service`.

### Accès depuis Internet (HTTPS)

Vos clients ouvrent la page `/acces` depuis leur téléphone, et Getaround n'envoie ses webhooks qu'en HTTPS.
Le plus simple sur un Raspberry est un tunnel (Cloudflare Tunnel ou Tailscale Funnel) ou un proxy Caddy
devant le port 8000. Mettez alors `COOKIE_SECURE=true`, `BASE_URL=https://…` et `FORWARDED_ALLOW_IPS`.

### Sauvegarde

Tout est dans `./data` (base SQLite, photos, logo, avis). `deploy/sauvegarde.sh <dossier>` en fait une
copie datée et cohérente ; planifiez-le avec cron.

## Mise en route (dans l'ordre)

1. **Véhicules** — nom, plaque, code du Master Lock, tarif journalier, puis ses **charges fixes** une par une
   (type, montant, mensuel / trimestriel / annuel, dates de début et de fin). Elles sont comptées au prorata des
   jours où elles courent ; le champ « coûts fixes non détaillés » reste disponible pour un montant global.
2. **Réglages → Société** — identité, **logo**, conditions générales de votre contrat.
3. **Réglages → Envoi du code d'accès** — choisissez SMS, e-mail ou les deux.
   - **SMS** : Twilio ou une passerelle HTTP. En mode « test », le SMS est seulement écrit dans le journal.
   - **E-mail avec Outlook.com / Hotmail / Microsoft 365** : connexion Microsoft (OAuth), voir ci-dessous.
   - **E-mail avec un autre service** : un serveur SMTP avec identifiant et mot de passe (Brevo, OVH, Gmail…).
     Avec Gmail, créez un « mot de passe d'application ». Le bouton « Envoyer un e-mail de test » vérifie la configuration.
     L'e-mail contient le code et le lien, jamais le code de la boîte à clés.
4. **Réglages → Getaround** — jeton d'API propriétaire (à demander à `owner-api@getaround.com`), puis
   communiquez à Getaround l'URL de webhook affichée. Sans webhook, la relève se fait toutes les 5 minutes.
5. **Réglages → Assistant** — clé d'API Claude, mode (brouillon conseillé au début), informations que
   l'assistant a le droit de donner.
6. **Réglages → Facturation** — jeton Pennylane, ou factures PDF locales.
7. **Réglages → Extension Chrome** — générez votre jeton.

### Envoyer les e-mails depuis Outlook (OAuth)

Microsoft n'accepte plus le mot de passe pour l'envoi d'e-mails depuis Outlook.com. SharedFleet se connecte
donc à votre compte comme une application : vous l'autorisez une fois, il reçoit un jeton (conservé chiffré),
et ne connaît jamais votre mot de passe.

1. **Inscrire SharedFleet chez Microsoft** (une seule fois) : [entra.microsoft.com](https://entra.microsoft.com),
   connexion avec votre adresse Outlook. Si le portail demande un annuaire (« tenant »), créez un compte Azure
   gratuit.
   - Applications → Inscriptions d'applications → **Nouvelle inscription** ; nom *SharedFleet* ; types de comptes :
     **Comptes Microsoft personnels uniquement** ; pas d'URI de redirection.
   - Onglet **Authentification** → « Autoriser les flux de clients publics » : **Oui**.
   - Onglet **Vue d'ensemble** → copiez l'**ID d'application (client)**.
2. **Réglages → E-mail** : Envoi « Outlook.com / Hotmail / Microsoft 365 », collez l'identifiant, type de compte
   « Personnel », Enregistrer.
3. **Se connecter avec Microsoft** : un code s'affiche ; ouvrez `microsoft.com/devicelogin` (sur l'ordinateur ou
   le téléphone), saisissez le code, connectez-vous et acceptez « Envoyer des e-mails ». La page se met à jour
   toute seule.
4. **Envoyer un e-mail de test.**

Cette « connexion par code » fonctionne même si le Raspberry n'est joignable qu'en `http://` sur votre réseau.
Les e-mails partent de votre adresse Outlook via l'**API Microsoft Graph** (HTTPS) et apparaissent dans vos
Éléments envoyés. C'est la méthode par défaut : Microsoft bloque souvent le SMTP des boîtes Outlook.com
(« SmtpClientAuthentication disabled »), mais pas Graph. La méthode SMTP (`smtp-mail.outlook.com`, XOAUTH2)
reste disponible dans les réglages ; après tout changement de méthode, cliquez sur « Reconnecter ». La connexion est renouvelée
automatiquement chaque jour ; si Microsoft la révoque, les réglages l'indiquent et il suffit de se reconnecter.

### Reprendre l'historique

- **Location directe déjà réalisée** : dans « Nouvelle location directe », cochez « Location déjà réalisée / reprise
  d'historique » (obligatoire si le départ est passé). Aucun code d'accès, aucun SMS ni e-mail, calendrier Getaround
  inchangé, contrat marqué « Signé hors application » avec le n° du contrat d'origine.
- **Location directe déjà saisie** : sur sa fiche, un administrateur peut la « Passer en reprise d'historique » :
  le code d'accès est retiré, rien n'est envoyé.
- **En masse** : `/locations/import-directes` (JSON : `contrat_ref`, `plaque`, `client`, `debut`, `fin`, `prix_ht`,
  `tva`, `km_inclus`, `depot`). Clé : le n° de contrat ; les clients doivent exister.
- **Locations Getaround** : `/locations/import-getaround`. `montant` est le **virement net** reçu (il peut être
  négatif : carburant retenu…) ; `retenues` (facultatif) les ajustements déduits ; `prix_ttc` et `frais_service`
  (facultatifs) les montants exacts s'ils sont connus.

### Revenus Getaround et TVA

Les prix Getaround sont TTC. Pour chaque location, l'application distingue :
- le **chiffre d'affaires** : le prix de la location **avant** frais de service, TTC = HT + TVA collectée ;
- les **frais de service** Getaround : une **charge** (mise en relation), avec sa TVA déductible ;
- les **retenues** (carburant, frais) : une charge ;
- le **virement** : prix − frais − retenues.

Exemple (frais 10 %, TVA 20 %) : location 120 € TTC → CA 100 € HT ; frais 12 € TTC (10 € HT) ; virement 108 €.
Sans prix ni frais fournis, le prix est reconstitué depuis le virement : (virement + retenues) ÷ (1 − taux de frais).
Les taux se règlent dans Réglages → Getaround (TVA à 0 si la société n'est pas redevable).

**Revenus complémentaires** (frais de retard, kilomètres supplémentaires, carburant, gestion d'une contravention,
refacturation d'amende, nettoyage, dommages, autre) : montants TTC, chacun avec son taux de TVA (réglable par type
dans Réglages → Revenus complémentaires, et ligne par ligne). Ils s'ajoutent au chiffre d'affaires et à la TVA
collectée. Par l'import : `"revenus_complementaires": [{"type": "retard", "montant": 25, "libelle": "…", "tva": 20}]`,
compris dans le virement (`montant`), qui en est diminué pour retrouver le prix de la location ; liste absente =
on garde les précédents, liste vide = on les retire. Sur la fiche d'une location : ajout à la main (revenus perçus
hors virement, ou location directe : ils figurent alors sur la facture). Le pilotage affiche une
estimation de la TVA des locations : collectée, déductible sur les frais de service, solde.

**Supprimer une location directe** (administrateurs) : en bas de sa fiche. Suppression définitive de la location,
de ses états des lieux et de leurs photos, sans rien envoyer au client ; le créneau bloqué sur Getaround est libéré.
Refusée si la location est facturée ou rattachée à une contravention (annulez-la plutôt). Une trace est gardée
(qui, quand, quoi) et une référence LOC-xxxxx supprimée n'est jamais réattribuée.

Au démarrage, l'application ajoute d'elle-même à la base les colonnes apparues dans une nouvelle version
(migration légère, sans perte de données).

### Dossier des contraventions

Déposez les avis (PDF, JPG, PNG) dans `data/org_<n>/contraventions/a_traiter` — le chemin exact est affiché
dans la page Contraventions. Partagez ce dossier en réseau (Samba) pour y glisser vos scans. Il est relevé
toutes les 2 minutes ; les fichiers lus sont archivés dans `traitees/`.

Avec une clé Claude, les scans et photos sont lus. Sans clé, seuls les PDF contenant du texte le sont.

### Extension Chrome

1. Chrome → `chrome://extensions` → activer le **mode développeur** → **Charger l'extension non empaquetée** → dossier `extension/`.
2. Cliquer sur l'icône SharedFleet → **Connexion** → adresse de l'application + jeton.
3. Sur le site de désignation, ouvrir l'extension, choisir la contravention, **Remplir cette page** à chaque étape.

L'extension ne s'active que sur l'onglet où vous cliquez, n'écrase jamais un champ déjà rempli, ne coche
aucune case et ne valide rien.

## Comment c'est construit

```
Navigateur / téléphone client ──► FastAPI (app/main.py)
                                   ├─ routers/   pages (une par domaine : locations, flotte, messages, contraventions…)
                                   ├─ services/  règles métier et intégrations
                                   │    ├─ getaround.py   Owner API : locations, conducteurs, messages, indisponibilités, webhooks
                                   │    ├─ assistant.py   décision « répondre / transmettre » par Claude
                                   │    ├─ fines.py       lecture des avis + rapprochement plaque / date
                                   │    ├─ invoicing.py   fournisseurs de facturation (Pennylane, local)
                                   │    ├─ pdf.py         contrat et facture
                                   │    ├─ sms.py         fournisseurs SMS
                                   │    ├─ email.py       envoi SMTP (code d'accès)
                                   │    ├─ microsoft.py   connexion OAuth Outlook (jetons, XOAUTH2)
                                   │    ├─ dashboard.py   indicateurs
                                   │    └─ scheduler.py   tâches de fond (SMS, synchro, relève du dossier)
                                   └─ SQLite + fichiers dans DATA_DIR
Extension Chrome ──► /api/ext/* (jeton Bearer)
Getaround ──► /webhooks/getaround/<clé> (signature HMAC vérifiée)
```

Chaque table porte un `org_id` : l'application est multi-société dès maintenant, ce qui prépare le SaaS.
Les jetons d'API sont chiffrés en base avec `SECRET_KEY`.

## Limites connues

- **Déverrouillage Getaround** : l'API propriétaire ne propose aucun appel de déverrouillage ni de contrat.
  Pour une location directe, le parcours passe donc par la boîte à clés ; l'application bloque en revanche
  automatiquement le créneau sur le calendrier Getaround.
- **Pennylane** : requêtes écrites d'après la documentation v2, vérifiées contre un serveur simulé, pas
  encore contre un compte réel. Les factures sont créées en brouillon par défaut.
- **Getaround** : intégration écrite d'après la spécification OpenAPI officielle et testée contre une API
  simulée ; à valider avec votre jeton.
- **Outlook (OAuth)** : Graph et SMTP testés contre des serveurs simulés (et un vrai serveur SMTP local parlant
  XOAUTH2), pas encore contre le vrai compte Microsoft.
- **Extension** : les règles de remplissage reposent sur les libellés des champs et sont testées sur un
  formulaire fictif (`tests/extension/`). À ajuster dans `extension/fill.js` au premier essai réel sur l'ANTAI.
- **Contrat** : les conditions générales fournies sont un texte type ; remplacez-les par les vôtres et
  faites-les relire. L'acceptation est électronique simple (nom, date, adresse IP), sans signature qualifiée.
- **FPS** : traités comme « à payer puis refacturer ». Vérifiez votre situation avec votre conseil.

## Vers le SaaS

Déjà en place : isolation par société, rôles, fournisseurs interchangeables (SMS, facturation), secrets
chiffrés. Restera à faire : PostgreSQL à la place de SQLite, stockage objet pour les photos, file de tâches
séparée, abonnement et paiement, réinitialisation de mot de passe par e-mail, autres banques / outils de
facturation, publication de l'extension sur le Chrome Web Store.

## Logo et icônes

Tous les fichiers sont dans `app/static/brand/` :

| Fichier | Usage |
|---|---|
| `logo.svg` / `logo-dark.svg` | logo complet (fond clair / sombre) |
| `logo-mark.svg`, `logo-mark-1024.png` | symbole seul (trois véhicules) |
| `logo-1200.png` | logo complet en PNG, fond transparent |
| `favicon.svg`, `favicon-*.png`, `favicon.ico` | icône d'onglet (deux véhicules, lisible à 16 px) |
| `apple-touch-icon.png`, `icon-192.png`, `icon-512.png`, `site.webmanifest` | icône d'écran d'accueil (iPhone, Android) |

Les icônes sont déclarées dans `app/templates/_head_icons.html`, inclus par toutes les pages.

Le logo « Trio » (citadine, SUV, utilitaire) est généré par `tools/logo/generer_logo.py` (SVG), puis
`tools/logo/rendre_icones.js` produit les PNG et le `.ico`. Pour le retoucher : modifiez le générateur, relancez les
deux scripts, puis incrémentez `?v=` dans `_head_icons.html`, `base.html` et `auth_base.html` (les navigateurs gardent
longtemps l'ancienne icône en mémoire).

## Développement

```bash
.venv/bin/pip install -r requirements-dev.txt
```

```bash
.venv/bin/python -m pytest
```

```bash
node tests/extension/verifier_remplissage.js
```

```bash
DISABLE_SCHEDULER=true .venv/bin/uvicorn app.main:app --reload
```
