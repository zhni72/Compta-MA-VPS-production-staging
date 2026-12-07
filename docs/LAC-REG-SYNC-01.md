# LAC-REG-SYNC-01 — module de veille documentaire, v1.0.0

## Contrat et limites

Module autonome Python standard library, stockage SQLite documentaire séparé (application_id LACR), aucune importation de l'application comptable, aucune modification des barèmes, aucun dépôt EDI ni publication WordPress. Installation additive : fichiers nouveaux uniquement, refus des collisions, branche release/lac-core-01. Aucun pip install, commit ou push. L'état doit être dans un répertoire privé hors dépôt, protégé par les ACL de l'utilisateur. Les originaux sont des BLOB opaques, jamais exécutés ni extraits; PDF vérifiés par signature/fin de fichier (pas une validation structurelle exhaustive). Archives ZIP conservées sans extraction. Aucun téléchargement lors de l'installation. Le registre n'est pas une archive probante signée ni un système RBAC; l'identité CLI des opérateurs est déclarative, à sécuriser avant production. Les dates d'effet sont validées humainement; aucun calcul automatique de droit.

P2A : 5 originaux historiques vérifiés par SHA-256; les versions locales sont distinctes des observations en ligne, mais les octets identiques partagent le même BLOB. L'origine et l'URL finale sont enregistrées. Une première observation en ligne n'est pas la preuve d'une nouvelle loi. `documents` liste les métadonnées; `export-original` restitue un original par identifiant avec contrôle SHA-256 sans écraser un fichier. Ne jamais ouvrir un original non vérifié dans un environnement privilégié.

P2B : liste de domaines HTTPS fermée, DNS public vérifié et connexion épinglée à une adresse IP résolue, TLS validé par le magasin de confiance Python, redirections contrôlées, sans proxy automatique, taille max 32 MiB par objet, timeouts de connexion/lecture, max 5 requêtes avec redirections. Les HTML d'index sont archivés séparément. Découverte de liens directs par extension, une profondeur uniquement; ne couvre pas les liens dynamiques JavaScript, formulaires ou téléchargements sans extension. Les index sans lien direct passent HOLD. Les liens en file sont traités par lots de 8; backlog et erreurs passent HOLD, chaque URL est tentée au plus une fois par passage. Les documents déjà collectés sont revisités après 15 jours. Une réussite de collecte signifie que le périmètre configuré a été traité, pas que toutes les publications d'un organisme ont été découvertes. Le portail CNSS et l'URL courte Notes circulaires DGI sont des points d'entrée candidats à qualifier. Aucun contournement des protections des portails. Respecter les conditions d'accès et les droits de diffusion; le module ne publie rien. Les changements binaires ne sont pas nécessairement des changements légaux. Pas de purge automatique. Prévoir quota, sauvegarde et restauration du registre avant mise en service.

P2C : création automatique d'un dossier DETECTED pour chaque version documentaire en ligne nouvelle ou modifiée. Le dossier contient l'URL, empreinte et lien vers version antérieure. Analyse d'impact métier et références juridiques saisies manuellement, revue puis approbation par un autre acteur déclaré. Dates ISO publication/effet obligatoires à la revue; INTEGRATED exige un SHA Git de 40 caractères déclaré par l'opérateur, sans vérifier ni exécuter la release. REJECTED terminal. Les transitions sont journalisées. Aucun changement automatique du logiciel. Export des métadonnées APPROVED/INTEGRATED seulement; publication éditoriale et droits à valider séparément. Pas d'extraction OCR, de comparaison sémantique des textes ou de calcul de taux automatisés.

## CLI (depuis la racine du dépôt)

Utiliser l'interpréteur du projet. Sous Windows, `$state = "$env:LOCALAPPDATA\LACOMPTA\regulatory-watch"` et `$python = '.\.venv\Scripts\python.exe'`.

- `& $python -B -m regulatory.cli --state $state seed --library "$env:USERPROFILE\Desktop\compt\Documentation"`
- `& $python -B -m regulatory.cli --state $state sync --online` : un passage explicite, code 2 si une source ou son backlog reste HOLD. Aucun retry automatique dans le passage.
- `& $python -B -m regulatory.cli --state $state status` : synthèse et dernières alertes.
- `& $python -B -m regulatory.cli --state $state documents` : identifiants et versions.
- `& $python -B -m regulatory.cli --state $state packs` : revue des dossiers.
- `& $python -B -m regulatory.cli --state $state export-original 1 --destination "$state\review"` : export d'un original (PDF ou .bin opaque).
- `& $python -B -m regulatory.cli --state $state transition 1 ANALYZED --actor "analyste" --note "Impact a verifier"` : exemple, jamais exécuter sur une vraie référence sans analyse.
- `& $python -B -m regulatory.cli --state $state transition 1 REVIEWED --actor "relecteur" --note "Justification" --legal-ref "Article et texte" --publication-date YYYY-MM-DD --effective-date YYYY-MM-DD` : renseigner les vraies dates.
- `& $python -B -m regulatory.cli --state $state transition 1 APPROVED --actor "approbateur" --note "Justification"` : approbateur distinct du relecteur.
- `& $python -B -m regulatory.cli --state $state export-approved` : métadonnées approuvées uniquement, sans publication.

## Planification (non activée)

Le wrapper `scripts/run_lac_reg_sync.ps1 -State <répertoire privé> -Online` est prévu pour une invocation quotidienne par le planificateur Windows, qui vérifie l'échéance de 15 jours par source et le dernier succès. En cas d'échec ou backlog, un passage ultérieur peut être requis; pendant la recette, ne pas relancer en boucle. Le moniteur CLI signale l'absence de réussite ou une réussite vieille de plus de 16 jours; il doit être exécuté par un ordonnanceur ou superviseur indépendant pour détecter une tâche qui ne se lance pas du tout. Événements persistés SQLite et codes de sortie 2; aucun SMTP, notification externe ou timer VPS activé dans cette livraison. La planification système, l'acheminement réel des alertes, la couverture des portails et les tests de sauvegarde/restauration restent à qualifier avant LIVE. Le module ne fait aucun accès à la base de production et n'est pas branché dans Docker ni WordPress.

## Sources

SGG : https://www.sgg.gov.ma/Bulletinofficiel.aspx
CNC : https://www.finances.gov.ma/fr/Nos-metiers/Pages/cnc-normes.aspx
DGI notes circulaires : https://www.tax.gov.ma/wps/portal/DGI/Documentation-fiscale/Notes-circulaires/ (URL candidate)
CGI 2026 : https://www.finances.gov.ma/Publication/dgi/2025/CGI-2026-FR.pdf
CNSS : https://www.cnss.ma/ (portail candidat)

## Recette ciblée

`python -B -m pytest -c regulatory/pytest.ini --noconftest tests/test_lac_reg_sync_01.py -q --tb=short` ; avec PYTEST_DISABLE_PLUGIN_AUTOLOAD=1, aucune fixture comptable. Tests hors ligne, temporaires, réseau simulé. L'import réel de cinq PDF a été effectué dans un répertoire temporaire par le fournisseur du paquet. La sonde réelle CGI a échoué sur la résolution DNS de l'environnement de test. Ne pas annoncer PASS de collecte en ligne ni de mise en production. Les réserves fiscales/EDI historiques ne sont pas modifiées par ce lot.
