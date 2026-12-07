# LAC-REG-SYNC-01-FIX — qualification locale

Version additive du correctif connecteurs, sans changement de schéma du registre.
- SGG : extraction des chemins BO littéraux (aucune exécution JS), liens HTML documentaires, index arabe et accueil français complémentaires. La pagination dynamique et la couverture exhaustive ne sont pas démontrées.
- DGI : URL publique indexée des notes circulaires (état de portail potentiellement périssable), catalogue MEF complémentaire filtré. Aucun accès authentifié ni contournement du 405.
- MEF/CNC : URL d'origine conservée ; timeout externe non résolu par un changement de code. Ne pas modifier DNS, proxy, certificats ou pare-feu à l'aveugle.
- CNSS : repli Windows Schannel uniquement sur erreur de certificat Python. curl système >= 8.4 requis ; pas de -k, pas de redirection automatique, pas de proxy, IP publique épinglée, redirections revalidées et limitées aux domaines CNSS. Échec conservé si le certificat ou la destination ne sont pas admissibles.
- Registre, documents, packs, cadence et restrictions de publication inchangés. Les anciennes sources restent obligatoires ; un complément ne masque pas un échec.
- Tests ciblés simulés : ils ne qualifient ni la connectivité Windows ni le HTML réel des portails. Les 21 tests historiques ne sont pas relancés intégralement ; seule l'assertion de configuration touchée est adaptée et retestée.
- Les index ne couvrent pas nécessairement tous les textes ; aucun PASS de couverture juridique exhaustive ne peut être déduit d'un succès HTTP.
