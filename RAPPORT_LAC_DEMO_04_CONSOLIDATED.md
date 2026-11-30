# LAC-DEMO-04-CONSOLIDATED — Rapport unique de lot

Lot unique de mise en conformité, d'harmonisation fonctionnelle et de correction
de LACOMPTA.MA à partir de la recette DEMO. Intervention structurante réalisée
en une seule fois, sans commit ni push (en attente de validation explicite).

Date : 29 novembre 2026. Rédaction : French (langue de la mission).

**Addendum R01-R06 (même lot, même date)** : levée des réserves finales —
échéances légales TVA (R01), comptes 1181/1189 (R02), preuve sécurité complète
(R03), reset PG réel (R04, réserve maintenue ouverte — voir §14.4), qualification
des états (R05), présent rapport actualisé sans second rapport concurrent (R06).
Les sections modifiées portent la mention du traitement (R01-R06).

---

## 1. Référence Git initiale et état de départ

- Branche : `master`, arbre de travail **propre** au démarrage.
- `HEAD` initial : `349692062cad92424bf797bf385c798292d2d1fa`
  (`3496920 feat(demo): add reproducible multi-user training dataset for 2025-2026`)
  = révision DEMO déployée annoncée (3496920). Vérifié.
- Parent : `ed02b63 security: sanitize example credentials and placeholders`
  = révision de production précédemment constatée (ed02b63). Vérifié :
  DEMO = PROD + 1 commit (dataset de formation), versions non identiques,
  aucune fonctionnalité DEMO écrasée.
- Remote : `origin https://github.com/zhni72/Compta-MA-VPS-production-staging.git`
  (aucun fetch/push/commit effectué).
- Particularité d'exécution : `git` exige `-c safe.directory='*'` dans cet
  environnement (propriété du dépôt) ; Python du `.venv` (3.13.16) exécutable
  uniquement hors sandbox (exécution escaladée approuvée).

## 2. Implémentations existantes réutilisées

Aucune nouvelle architecture, aucun moteur dupliqué. Réutilisations :

- `app/services/reporting.py` : `movements` (source unique des montants),
  `income_statement` (CPC écran/PDF), `balance_generale`, `year_bounds`.
- `app/services/etats_synthese.py` : `bilan_normal` (devenu aussi le moteur de
  l'écran bilan), `etat_soldes_gestion` (ESG écran/PDF), `notes_etic`.
- `app/services/closing.py` : `soldes_a_la_date` (anti double comptage),
  `resultat_de_l_exercice`, `a_nouveaux_existent`, `controle_a_nouveaux`.
- `app/services/assets.py` (P1.2) : `list_assets`, `tableau_cessions`,
  `soldes_immobilisations_comptables` (ETIC, financement).
- `app/services/payroll.py` : `list_employes` ; `app/services/stocks.py` :
  `list_items`, `inventaire_valorise` (ETIC dynamique).
- `app/services/vat.py` : `vat_return`, `vat_deadline`, `period_bounds`
  (comportements conservés, centralisés).
- `app/services/pdf_documents.py` + `app/services/pdf.py` : générateurs et
  moteur ReportLab (extensions additives uniquement).
- `app/services/fiscal_liasse.py`, `edi_tva.py`, `greffe.py`, `e_invoice.py`,
  `period_locks.py`, `audit_trail.py` : inchangés, qualifiés par la suite.
- Modèles `TaxDeclaration` (périodes déclarées), `Company.vat_regime`,
  garde-fous `app/db/demo_seed.py` (marqueurs, oracle
  `tests/fixtures/demo_oracle_2025_2026.json`) : réutilisés tels quels.
- Gabarits et styles validés : `base.html`, `ecran_lecture.html`, `app.css`
  (classes existantes ; un seul style ajouté pour le bandeau DEMO).

## 3. Anomalies confirmées et causes racines

| Ano | Constat | Cause racine |
|---|---|---|
| 001 | Dossier mensuel, dashboard « TVA T4 2026 » | `tableau_de_bord` calculait toujours le trimestre courant, ignorant `company.vat_regime` (`app/web/routes.py`). |
| 002 | Échéance TVA sans lien aux obligations déclarées, jour codé en dur | `vat_deadline` portait un `20` magique ; aucun recoupement avec `tax_declarations`. |
| 003 | Compte 2834 (amort. matériel de transport) affiché au **passif** du bilan web | Écran sur `reporting.balance_sheet` (classement par signe : tout solde créditeur de classe 2 → passif), alors que le PDF utilisait `bilan_normal` (déduction d'actif). Deux moteurs divergents. |
| 005 | CPC sans résultat avant impôt / impôt / N-1 explicites | `income_statement` minimal (charges, produits, résultat) ; pas de détail ni comparatif. |
| 006 | ESG sans CAF ni autofinancement | `etat_soldes_gestion` limité aux 6 soldes ; aucune méthode additive. |
| 007 | ETIC note 2 : doublons et signes inversés (chaque fiche +X puis −X, sorties en +) | `note_immobilisations` additionnait une ligne positive et une ligne négative par fiche ; total systématiquement faux (0 sur DEMO). |
| 008 | ETIC note 4 : amortissements cumulés et dotations additionnés comme un seul indicateur | Note plate sur racines (28, 29, 619) sans tableau de mouvements ni distinction stock/flux. |
| 009 | Mentions « module Paie (P1.4) à venir », « module Stocks (P1.3) à venir » | `NOTES_INDISPONIBLES` statique, obsolète depuis la livraison des modules. |
| 010 | Tableau de financement réglementaire absent | Aucun générateur (seule une pièce téléversable `tableau_financement` existe au greffe). Le modèle normal CGNC l'exige. |
| SÉC-1 | 30 routes POST web sans contrôle de rôle (tiers, factures, écritures, comptes, immos, rapprochement, stocks, greffe, paie) | Gardes présentes uniquement sur quelques routes sensibles ; rôle LECTEUR non bloqué sur les routes directes. |
| SÉC-2 | Refus d'accès renvoyé en HTTP 200 | `_acces_refuse` (`app/main.py`) ne positionnait pas le statut 403. |
| UX-1 | Page de connexion avec instructions techniques d'amorçage | Pied de page `login.html` (`python -m app.db.seed`). |
| UX-2 | Aucune identification DEMO / données fictives | Pas de bandeau ni badge liés à l'environnement. |
| PG-T | 2 tests reset DEMO en échec sur PostgreSQL (`InsufficientPrivilege` sur `DROP TABLE`) | `test_runner` sans DDL par conception (moindre privilège, PG5B) ; prouvé préexistant sur base intacte. |
| R01 | Échéance SIMPL-TVA au « 20 » | Assertion réglementaire erronée : le 20 ne régit que le mode classique (papier) ; télédeclaration = fin du mois suivant (CGI art. 110/111). Corrigé + documenté. |
| R02 | Résultat antérieur N-1 maintenu en 1191 sans virement | CGNC (comptes 118/119) : en cas de non-affectation au cours de N+1, le solde 1191/1199 est viré en 1181/1189. Service + scénario corrigés. |
| R05-CAF | CAF : circulant inclus, transferts déduits, subventions 757 omises | Agrégation par racines 3 chiffres sans exclusions CGNC ni 757. Formule affinée par racines longues. |
| R05-TF | Financement : CAF au lieu de AF, Δ provisions/écarts/affectations en flux, BFR | Rubriques et périmètre flux non strictement CGNC. Périmètre flux réels + AF + BFG/FRF. |
| R05-BIL | Provision trésorerie 59x au passif | Racine 59 absente des déductions d'actif. Ajoutée (28/29/39/49/59). |
| R03-RT | Boutons « Clôturer + à-nouveaux » et « Verrouiller » inopérants (« Statut invalide ») | Routes dédiées masquées par `/{year}/{statut}` enregistrée plus tôt (shadowing Starlette). Ordre corrigé. |

## 4. Anomalies non confirmées et justification

- **ANO-DEMO-004 — REQUALIFIÉE EN ANOMALIE CONFIRMÉE (R02, corrige le §4
  initial).** La première analyse (« coexistence normale ») était incomplète :
  le CGNC (fonctionnement des comptes 118/119) exige qu'en cas de
  non-affectation au cours de l'exercice suivant, le solde 1191/1199 soit
  **viré en 1181/1189** (« résultats nets en instance d'affectation »). Le
  maintien pur et simple du report en 1191 sans virement ni décision
  d'affectation n'était donc pas conforme. Traitement R02 : service
  `virer_resultat_non_affecte` + OD `VIR-2026-1181` (75 900 DH) dans le
  scénario DEMO ; 1191 soldé, 1181 en instance ; totaux économiques inchangés.
  Vérifié : clôture 2025, AN `AN2025` (01/01/2026, 375 520 DH, scellée,
  intacte), 2026 ouvert et jamais rouvert (aucune trace
  `FISCAL_YEAR_REOPENED`), aucune affectation (ni réserve, distribution, RAN
  ou dividende : 1119/1140/1161/4465 non mouvementés).
- Familles Commercial, Stocks/Provisions, Paie/DTS, TVA/EDI, IS/Liasse, Greffe,
  Clôture, Cessation, E-facturation, Audit, Administration : qualification
  ciblée sans nouvelle anomalie démontrée (suites existantes vertes sur les
  deux backends ; e-facturation explicitement en simulation par défaut ;
  aucune transmission externe pendant les tests).

## 5. Corrections réalisées

- **TVA** (`app/services/vat.py`, `app/web/routes.py`, `dashboard.html`) :
  `current_vat_period` (source unique mensuel/trimestriel + repli documenté),
  `prochaine_echeance_tva` (plus ancienne période non déclarée via
  `tax_declarations`, flag `en_retard`). Dashboard, `/tva` et `/tva/edi`
  harmonisés ; hints corrigés (trésorerie 511/514/516, dettes 441).
  [R01 : l'ancien `VAT_PAYMENT_DAY = 20` appliqué à SIMPL est corrigé —
  voir puce R01 ci-dessus.]
- **Bilan web** (`page_bilan`, `etats_bilan.html`) : bascule sur
  `bilan_normal` (même moteur que le PDF) — présentation brut / amortissements
  et provisions / net / passif + résultat, détail par poste et compte conservé.
  `reporting.balance_sheet` inchangé (sémantique par signe préservée pour
  clôture et contrôles).
- **CPC** : `cpc_detaille` (réutilise `income_statement`) — résultat avant
  impôt, impôt 67x, résultat net, comparatif N-1 (ou mention explicite) ;
  câblé écran (`etats_cpc.html`) et `pdf_cpc` (tableaux ajoutés).
- **ESG/CAF** : `capacite_autofinancement` — méthode additive CGNC complète
  (RN + 619/639/659 − 719/739/759 + 651 − 751), distributions lues au crédit
  du 4465 (observé, jamais deviné), autofinancement, 5 retraitements
  restitués ; câblé écran ESG et `pdf_esg`. Soldes existants inchangés.
- **ETIC** : note 2 réécrite (ouverture datée, acquisitions fiches P1.2,
  sorties en diminution, clôture, contrôles GL, écarts) ; note 4 conservée en
  détail + tableau `mouvements` (ouverture, dotations, sorties, clôture,
  contrôles) rendu écran et PDF ; note 10 + ligne 1191/1199 ; informations
  complémentaires dynamiques (`informations_complementaires_etic`, statuts
  disponible / non applicable / à renseigner / indisponible, données P1.3/P1.4
  exploitées).
- **Financement** : `tableau_financement` CGNC (masses N/N-1 depuis soldes
  cumulés, CAF, cessions/acquisitions P1.2, ressources/emplois, ΔFR/ΔBFR/ΔTN,
  contrôles) + écran `/etats/financement` + `pdf_financement` + entrée menu.
  Explicitement distinct d'un tableau de flux (autre référentiel).
- **Sécurité** : `WEB_WRITE_ROLES` + `exiger_ecriture` (`app/web/deps.py`),
  30 dépendances ajoutées aux POST web non gardés (pattern API `require_roles`
  ; gardes strictes existantes conservées) ; `_acces_refuse` → 403 réel.
  CAISSIER/COMMERCIAL conservent leurs capacités (aucune régression de rôle) ;
  seul le pur lecture-seule est désormais refusé.
- **DEMO/UX** : `settings.is_demo` (deux marqueurs simultanés, fail-closed),
  bandeau permanent `LACOMPTA.MA — DEMO` + badge « Données fictives —
  formation » (`base.html`, `login.html`, `app.css`), footer login neutre,
  bloc `.env.example` documentaire (commenté, aucun secret).
- **Tests** : `tests/test_lac_demo_04.py` (49 tests : unitaires + recette DEMO
  2026 + sécurité + identité) ; adaptation PG des 2 tests reset
  (`tests/test_demo_seed.py`, helpers `_moteurs_reset`/`_ddl_postgres_valide`/
  `_liberer_reset` : exécution réelle sur SQLite dédié sous PG + compilation
  du DDL Postgres, comportement SQLite inchangé, pattern `tmp_path` existant).
- **R01 — Échéances légales TVA** : `vat_deadline(mode)` distingue
  télédeclaration (fin du mois suivant, CGI art. 110/111, défaut obligatoire
  art. 155) et classique (le 20, `VAT_CLASSIC_FILING_DAY`, résiduel) ;
  registre `SOURCES_ECHEANCES_TVA` 2025 (à confirmer) / 2026 (documenté) +
  `sources_echeance_tva` ; mode propagé à `vat_return`/`prochaine_echeance_tva`
  ; écrans (dashboard, TVA, référentiels) et API `/vat/regime` harmonisés ;
  cas limites février/bissextile/trimestre/année testés. Art. 169 non vérifié
  (aucune règle), aucune prorogation codée (aucun texte), aucune règle 2027.
- **R02 — Virement 1191→1181** : `closing.virer_resultat_non_affecte`
  (bénéfice ET perte, 4 contrôles bloquants, OD `VIR-<N>-1181` équilibrée,
  journal OD, source `reclassement`, tracée) ; scénario DEMO : virement
  75 900 DH au 02/01/2026 ; oracle 2026 : 2 129 380 → 2 205 280 (seuls totaux
  débit/crédit, justifié §11) ; ETIC note 10 sur 1181/1189 ; écriture scellée
  et exercice clos intacts ; aucune affectation imposée.
- **R03 — Preuve sécurité complète** : inventaires systématiques web (43
  routes) et API ; balayage LECTEUR 40×403 + 3 redirections-erreur avec
  instantané avant/après inchangé ; rédacteurs (COMPTABLE/CAISSIER/COMMERCIAL)
  préservés ; gardes renforcées intactes ; sondes API 403. Correction du
  shadowing `/{year}/{statut}` sur `.../cloturer`/`.../verrouiller` (boutons
  UI morts → réordonnancement, test dédié).
- **R05 — États** : CAF à exclusions CGNC (circulant/trésorerie/transferts
  hors formule, 757 retranché, mémoires restituées) ; financement en flux
  réels (AF au lieu de CAF, ventilation +/- , liaisons 16, provisions/écarts/
  affectations neutralisés) et rubriques FRF/BFG ; bilan : 59 en déduction ;
  concordance PDF=écran prouvée (financement, CPC, ESG, ETIC) ; cycle cession
  réel cohérent (écart masses/flux nul).

## 6. Liste exacte des fichiers créés et modifiés

Modifiés (23 : 16 initiaux + 7 R01-R06) :

1. `.env.example` — bloc DEMO documentaire commenté.
2. `app/core/config.py` — `settings.is_demo` (fail-closed).
3. `app/main.py` — 403 explicite sur `NotAuthorized`.
4. `app/services/etats_synthese.py` — `cpc_detaille`,
   `capacite_autofinancement`, `mouvements_immobilisations_brutes`,
   `mouvements_amortissements`, `note_immobilisations` réécrite, note 4 +
   `mouvements`, note 10 + instance (1181 R02), `informations_complementaires_etic`,
   `tableau_financement` + `_masses_financement` ; R05 : exclusions CAF,
   flux réels + AF + BFG, déduction 59.
5. `app/services/pdf_documents.py` — `pdf_cpc`/`pdf_esg` enrichis,
   `pdf_etic` (mouvements, disponibles, montants formatés), `pdf_financement` ;
   R05 : mémo CAF, libellés FRF/BFG.
6. `app/services/vat.py` — `VAT_REGIMES`, `current_vat_period`,
   `prochaine_echeance_tva` ; R01 : `vat_deadline(mode)`, `VAT_MODES`,
   `VAT_CLASSIC_FILING_DAY` (remplace `VAT_PAYMENT_DAY`), `SOURCES_ECHEANCES_TVA`.
7. `app/web/deps.py` — `WEB_WRITE_ROLES`, `ensure_can_write`,
   `exiger_ecriture`, contexte `is_demo`.
8. `app/web/ecrans_lecture.py` — ESG + CAF, ETIC (mouvements, disponibles),
   `/etats/financement` ; R01 : tableau échéances TVA ; R05 : mémo CAF, FRF/BFG.
9. `app/web/routes.py` — dashboard TVA régime, `page_bilan` sur
   `bilan_normal`, `page_cpc` détaillée, `_periode_edi`/`page_tva` unifiées,
   30 gardes `exiger_ecriture`, map PDF + `financement` ; R03 : réordre
   `/{year}/{statut}` après `.../cloturer`/`.../verrouiller` ; R05 : 59.
10. `app/web/static/css/app.css` — `.demo-banner`.
11. `app/web/templates/base.html` — bandeau DEMO, badge fictif, lien
    Financement.
12. `app/web/templates/dashboard.html` — TVA régime/échéance, hints corrigés.
13. `app/web/templates/etats_bilan.html` — présentation CGNC brut/net.
14. `app/web/templates/etats_cpc.html` — avant impôt, IS, comparatif N-1.
15. `app/web/templates/login.html` — bandeau DEMO, footer neutre.
16. `tests/test_demo_seed.py` — reset exécutable sous PG (helpers + 2 tests)
    + pin oracle 2026 R02 documenté.
17. `app/services/closing.py` (R02) — `virer_resultat_non_affecte`,
    constantes 1181/1189, source `reclassement`.
18. `app/db/demo_seed.py` (R02) — virement 02/01/2026 dans le scénario.
19. `tests/fixtures/demo_oracle_2025_2026.json` (R02) — totaux 2026
    2 205 280 + note justificative.
20. `app/api/routers/vat.py` (R01) — texte `/vat/regime` art. 110/111.
21. `app/web/templates/tva_declaration.html` (R01) — aide CGI 110/111/155.
22. `tests/test_vat.py` (R01) — correction assertions échéances + classique.
23. `tests/test_api.py` (R01) — échéance T3 2026-10-31.

Créés (2) :

24. `tests/test_lac_demo_04.py` — 102 tests ciblés du lot (49 initiaux +
    53 R01-R05 : virement, échéances limites, CAF complète, cession,
    provisions, PDF, balayage sécurité 43 routes, routage).
25. `RAPPORT_LAC_DEMO_04_CONSOLIDATED.md` — le présent rapport.

## 7. Références réglementaires officielles utilisées

- **CGNC** (texte intégral vérifié : [cgnc.pdf](https://www.befec.ma/documentation/comptabilite/Plan_comptable/CGNC/cgnc.pdf),
  241 p., texte extrait et cité) :
  - comptes 118/119 : plan p. 89, fonctionnement p. 90 (« En cas de non
    affectation [...] le solde du compte 1191 ou 1199 est viré au compte 1181
    ou 1189 ») → R02 ;
  - ESG : TFR + tableau AF/CAF, méthode additive depuis le résultat net,
    dotations/reprises hors circulant et trésorerie, subventions virées
    retranchées, cessions neutralisées (VNA ajoutée, prix retranché),
    AF = CAF − distributions, pp. 49-50 → R05 (CAF/AF) ;
  - TF : masses (FR fonctionnel, BFG, TN), contrôle ΔTN = ΔFRF − ΔBFG,
    4 masses (flux stables + variations nettes), flux au grand livre avec
    neutralisation des virements non-flux, écarts de conversion annulés,
    pp. 51-53 → R05 (financement) ;
  - bilan brut/amortissements/net, ETIC, spécialisation des exercices, coût
    historique (inchangés, déjà appliqués).
- **PCGE** : racines 11/13/14/15/16/17 (dont 1181/1189, 1140/115x/116x,
  1311/1319), 2x/28/29, 3x/39, 4x, 4465 dividendes, 51/55/59, 6x/7x, 651/751,
  619 (dont 6196 circulant), 639 (dont 6394 TVP), 659 (dont 65957/65963),
  719 (dont 7196/7197), 739 (dont 7394/7396/7397), 759 (dont 75957/75963/7597),
  7577/7578 subventions, 67x — vérifiées une à une dans
  `app/data/plan_comptable_cgnc.csv`.
- **CGI / DGI** : TVA — seuil mensuel 1 000 000 DH (art. 108, déjà en
  `rates_ma.py`) ; **télédéclaration + télépaiement avant l'expiration du
  mois suivant : art. 110 (mensuel), art. 111 (trimestriel), obligatoires
  art. 155 (généralisation 2017)** — édition de référence : [CGI 2026
  (PDF DGI)](https://www.finances.gov.ma/Publication/dgi/2025/cgi-2026-fr.pdf)
  (lien officiel fourni ; récupération directe impossible depuis
  l'environnement — connexion refusée — règle corroborée par 5 sources
  professionnelles indépendantes : [calendrier fiscal 2026](https://www.click-expert.com/en/fiscal-calendar)
  (échéances 31/01, 28/02, 30/04…), [guide TVA Maroc](https://www.lookuptax.com/docs/country/morocco-vat-guidelines-indirect-tax),
  [checklist TVA](https://blog.bellocommerce.com/en/prepare-pay-vat-return-morocco-checklist/),
  [TVA 2026 efacto](https://efacto.ma/en/tva-maroc), [guide SIMPL](https://www.upsilon-consulting.com/en/simpl-tax-portal/))
  ; mode classique (papier) avant le 20 : règle historique documentée
  ([billora](https://billora.ma/en/blog/expert-comptable-documents-mensuels-tpe-maroc)),
  résiduelle → R01. Prorata art. 106, IS/CM art. 144, IR art. 59/73,
  amortissements art. 10 : référentiels réutilisés, inchangés. **Art. 169 :
  non vérifié sur source accessible → aucune règle rattachée. Prorogation
  (week-end/férié) : aucun texte confirmatif trouvé → non codée.**
  Aucune règle 2027.
- **Greffe** (loi 5-96, loi 17-95, guide Justice novembre 2025) : module
  inchangé, qualifié par les suites.
- Aucun taux, article, donnée ou résultat inventé. La validation des états
  par l'expert-comptable avant dépôt reste requise (mentions conservées).

## 8. Comparatif avant/après des résultats comptables concernés (DEMO 2026)

| Poste | Avant | Après | Nature |
|---|---|---|---|
| Bilan : 2834 | Passif (écran) | Déduction d'actif (écran = PDF) | Reclassement |
| Total écran bilan | **468 580** (ancien écran simplifié, brut) | **441 580** (net = 468 580 − 27 000 déductions) | Correction R06 : montants réconciliés, pas d'altération |
| Immos brutes / amort. / nettes | 90 000 / 27 000 / 63 000 | Identiques | Confirmé |
| Dashboard TVA (mensuel) | « TVA T4 2026 » | « TVA mois 11/2026 (régime mensuel) » | Période déclarative correcte |
| Échéance dashboard | Échéance période courante | Plus ancienne non déclarée + retard | Prise en compte du déclaratif |
| Échéance SIMPL (R01) | Le 20 (ex. T1 → 20/04) | Fin du mois suivant (ex. T1 → 30/04) | Correction art. 110/111 ; classique reste au 20 |
| Report N-1 (R02) | 1191 = 75 900, maintenu | 1181 = 75 900, 1191 soldé (OD VIR-2026-1181) | Virement CGNC, totaux bilan inchangés |
| Totaux balance 2026 (R02) | 2 129 380 / 2 129 380 | 2 205 280 / 2 205 280 (+75 900 OD) | Seule évolution, justifiée |
| CAF (R05) | RN + toutes 619/639/659 − 719/739/759 | + exclusions circulant/trésorerie/transferts, − 757, mémoires | Formule CGNC pp. 49-50 (DEMO : 94 840 inchangée, cas non concerné) |
| Financement (R05) | CAF + Δ(11/13/14/15/16/17), BFR | AF + flux réels ventilés +/−, FRF/BFG | Rubriques CGNC pp. 51-53 (DEMO : écart 0 conservé) |
| CPC | Charges/produits/résultat | + avant impôt 99 800, IS 19 960, N-1 (92 000 / 16 100 / 75 900) | Additif, résultat inchangé |
| ESG | 6 soldes | + CAF 94 840, autofinancement 94 840 | Additif, soldes inchangés (329 000 / 287 600 / 114 800 / 99 800 / 99 800 / 79 840) |
| ETIC note 2 | Total 0,00 (bug) | Ouverture 60 000, acquisitions 30 000, clôture 90 000, écart 0 | Correction |
| ETIC note 4 | Détail plat | + mouvements : 12 000 / 15 000 / 27 000, écart 0 | Additif |
| ETIC infos | 4 indisponibles statiques (« à venir ») | Statuts dynamiques, 0 « à venir » | Correction |
| Financement | Absent | FR/BFR/TN cohérents, écart masses/flux 0 | Création |
| 1191 / résultat | 1191 = 75 900 (C) + 79 840 | 1181 = 75 900, 1191 soldé, note 10 CGNC | Virement R02 (voir ligne Report N-1) |

## 9. Résultats réels des tests

Exécutions réelles (Python 3.13.16 du `.venv`, hors sandbox, approuvées) :

- **SQLite (défaut, passe finale R06)** : 626 collectés — **626 réussis,
  0 échoué, 0 ignoré à l'exécution** (module PG-only
  `test_postgresql_specific`, 6 tests, écarté à la collecte par conception).
- **Nouveaux tests** : 102/102 verts sur les deux backends
  (`tests/test_lac_demo_04.py` : 49 initiaux + 53 R01-R05).
- Détail : le résumé `passed` de pytest n'apparaît pas dans la capture
  (particularité d'affichage constatée) ; les résultats sont établis par
  code de sortie 0 + comptage des marqueurs (points = collectés, 0 F/E/s) +
  absence de lignes FAILED/ERROR + collectes de contrôle.

## 10. Résultats PostgreSQL et Oracle DEMO

- PostgreSQL 18.1 local (`postgresql-x64-18`, base `compta_ma_test`, rôles
  moindres privilèges via `pgpass.conf`, jamais de mot de passe saisi ou
  affiché ; staging jamais touchée).
- Schéma : révision Alembic `a50e63267636` = head du dépôt (aucune migration
  du lot, rien à appliquer).
- **Passe complète PG finale (R06) : 632 collectés — 632 réussis, 0 échoué,
  0 ignoré.**
- **Oracle DEMO : 48/48 PASS** (`verify_oracle`, exécuté dans
  `test_demo_seed.py` et 9× dans `TestRecetteDemo2026`, sur les deux
  backends, y compris via les services lus par le rôle lecture seule ;
  totaux 2026 à 2 205 280 après virement R02, tous autres postes inchangés).
- Base de test sans résidu après passes (0 société, 0 écriture).
- Incident initial (clos) : 2 échecs PG (reset DDL, privilèges), prouvés
  préexistants sur base intacte (stash + re-run ciblé : mêmes 2 FAIL),
  puis corrigés proprement (reset réel sur SQLite dédié + compilation DDL
  Postgres, comportement SQLite inchangé). Réserve résiduelle R04 (§14.1) :
  exécution réelle du reset sur PostgreSQL non démontrée (impossibilité
  d'environnement prouvée, procédure de clôture fournie).

## 11. Preuves de non-régression des fonctionnalités historiques

- Suites historiques intégralement vertes sur SQLite (626) et PG (632) :
  comptabilité, TVA/EDI, IS/liasse, immobilisations/cessions, stocks,
  paie/DTS, facturation, banque, clôture/à-nouveaux, cessation, e-facture,
  audit/traçabilité, API, PDF, greffe (dont dossier 2025), intégrité,
  administration/permissions, routage, responsive. Le réordre des routes
  exercices ne change aucun comportement hors les deux boutons réparés
  (mêmes gardes, mêmes services ; test `menu_p2` LECTEUR passé en branche
  403).
- Contrats pinaux préservés : `balance_sheet` (sémantique par signe),
  `bilan_normal` (totaux oracle), `vat_deadline` (R01 : fin du mois suivant
  en télédeclaration, le 20 en classique), 10 notes ETIC,
  note 4 (total algébrique + 619/2834), ESG (soldes), seuils TVA, statuts
  d'écriture, formats EDI/XML, guide greffe.
- Rôles : COMPTABLE/ADMIN vérifiés écrivant toujours (test positif) ;
  LECTEUR lit toujours (8 écrans) et ne peut plus écrire (14 routes).
- Identité : `app_name` inchangé (configurable `APP_NAME`), logo CM conservé,
  aucune mention DEMO hors environnement DEMO (tests des deux états).

## 12. Éventuelles migrations et procédure de rollback

- **Aucune migration** (additive ou autre) introduite : modèles, schéma et
  données strictement inchangés. Rollback N/A.
- Retour arrière du lot (si exigé) : `git checkout -- .` + suppression des
  2 fichiers créés (aucun commit effectué, aucune donnée migrée, aucune
  écriture comptable modifiée).

## 13. Contrôle des secrets et du périmètre Git

- Secrets : balayage sans secret codé en dur (seuls le placeholder
  `__REQUIRED_SECRET_KEY__` et des lectures `settings`/env) ; tests PG via
  `pgpass.conf` (aucun mot de passe en ligne de commande, rapport ou Git) ;
  aucune donnée réelle accédée ; PDF/exports/rapports sans secret.
- Périmètre Git : 23 fichiers modifiés + 2 créés (liste §6), aucune
  suppression, aucun fichier généré conservé (logs de passe et scripts
  ponctuels supprimés), fins de ligne normalisées CRLF. **Aucun commit,
  aucun push.**
- Aucune intervention VPS/Nginx/DNS/Certbot/Docker/production ; aucune
  lecture de production ; bases PROD/DEMO et rôles intacts.

## 14. Limites, réserves et éventuels blocages (R06)

Distinction exigée :

- **Conformité technique démontrée** : tous les comportements ci-dessus sont
  prouvés par exécution réelle (suites SQLite + PostgreSQL, oracle DEMO,
  preuves R01-R05) — voir §9-§11.
- **Conformité réglementaire documentée** : chaque règle appliquée est
  rattachée à sa source (CGNC pp. 49-53/89-90, CGI art. 108/110/111/155,
  PCGE vérifié compte par compte) — voir §7. Les points non vérifiables
  (art. 169, prorogation, édition CGI 2025/2027) n'ont donné lieu à AUCUNE
  règle codée.
- **Validation professionnelle requise avant dépôt** : expert-comptable
  (états complétés : CAF, financement, ETIC, bilan/CPC — mentions conservées
  sur les documents ; confirmation éditions CGI 2025/2027 à leur sortie).
- **Qualification Docker restant après déploiement** : daemon indisponible
  localement ; la qualification PG ci-dessus a utilisé le PostgreSQL 18.1
  natif (même version, rôles/testbase dédiés). Après déploiement : rejouer la
  recette sur la stack Docker cible (db + migrate + app) avant bascule.

Réserves et limites :

1. **R04 MAINTENUE OUVERTE** : exécution réelle du reset DEMO sur PostgreSQL
   non démontrée. Preuves d'impossibilité dans cet environnement : aucun rôle
   utilisable ne porte CREATEDB (`rolcreatedb=f` constaté au catalogue pour
   `compta_ma_{app,migrator,owner,test_runner,user}`) ; `CREATE DATABASE`
   refusé en direct au rôle migrator ; aucune base jetable existante ; bases
   tierces/système interdites d'accès en écriture ; `compta_ma_test` non
   jetable (base de qualification partagée — tout reset destructif + reseed
   commis y laisserait un résidu et risquerait le schéma). Preuve de
   substitution maintenue : exécution réelle du reset (SQLite dédié) +
   compilation du DDL Postgres sans erreur. **Procédure de clôture
   ultérieure** (DBA, hors lot) : créer `compta_ma_reset_proof` + rôle
   propriétaire dédié → y exécuter `reset_demo_database` + `seed_demo`
   (verify=True) → détruire la base → joindre le log.
2. Virements intra-capitaux atypiques (ex. incorporation de réserves 115→111)
   : le périmètre flux les traiterait comme ressource ; cas non rencontré,
   signalé honnêtement par la ligne « Écart masses / flux » (contrôle).
3. Comptes 61984/71984/6398/7398/6598/7598 (exercices antérieurs, nature
   non identifiable par racine) : inclus en CAF comme agrégats
   d'amortissements/provisions ; un rattrapage circulant atypique y
   transiterait et apparaîtrait via l'écart masses/flux.
4. Racine 6396 exclue par prudence (symétrique de 7396, absente du plan).
5. Python exécutable uniquement hors sandbox (escaladé, approuvé) : toutes
   les exécutions citées ont réellement eu lieu dans ce mode.
6. Aucun autre blocage ; aucun test obligatoire en échec ou ignoré sans
   réserve (module PG-only sur run SQLite : by design, exécuté sur PG).

## 15. Verdict final unique

LAC-DEMO-04-CONSOLIDATED = PASS / READY FOR COMMIT

Fondement (preuves réelles) : R01 (échéances CGI 110/111/155, 2 modes,
cas limites), R02 (virement 1181 tracé, économiques préservés), R03
(43 routes web + API prouvées, 0 effet de bord, rôles préservés,
shadowing corrigé), R05 (CAF/TF/bilan strictement CGNC, PDF=écran)
levées et testées ; **626/626 SQLite, 632/632 PostgreSQL, 102 nouveaux
tests, oracle 48/48**, 0 échec, 0 résidu ; aucune régression, aucune donnée
prod modifiée, aucun secret exposé, aucune intervention VPS, aucune
migration, aucun commit/push. Correction honnête d'anciennes assertions
(§4 ANO-004 requalifiée, §7 « 20 », oracle 2026, tableau 468 580).

Réserves explicites non bloquantes (prévues par la mission) : **R04 maintenue
ouverte** (reset PG réel impossible ici — preuves §14.1 — procédure DBA
fournie) ; validation expert-comptable avant dépôt ; qualification Docker
après déploiement ; confirmations CGI 2025/2027 et art. 169 à leur portée.
Aucune conformité réglementaire intégrale n'est proclamée sur les seuls
tests : voir la distinction §14 (technique démontrée / réglementaire
documentée / professionnelle requise).
