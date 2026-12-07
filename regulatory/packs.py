"""Human-reviewed impact record. Never writes an application or public site."""
from datetime import date
import re
from .registry import event, transaction


def transition(c,pack_id,target,actor,note,legal_ref=None,publication_date=None,effective_date=None,release_ref=None):
    if not actor.strip() or not note.strip():
        raise ValueError('Acteur et justification obligatoires')
    with transaction(c):
        p = c.execute('SELECT * FROM packs WHERE id=?',(pack_id,)).fetchone()
        if not p:
            raise ValueError('Pack absent')
        allowed={'DETECTED':{'ANALYZED','REJECTED'},'ANALYZED':{'REVIEWED','REJECTED'},'REVIEWED':{'APPROVED','REJECTED'},'APPROVED':{'INTEGRATED','REJECTED'}}
        if target not in allowed.get(p['status'],set()):
            raise ValueError('Transition interdite')
        if target=='ANALYZED':
            c.execute('UPDATE packs SET analysis=?,legal_ref=? WHERE id=?',(note,legal_ref,pack_id))
        if target=='REVIEWED':
            if not legal_ref or not publication_date or not effective_date:
                raise ValueError('Reference legale et dates requises')
            for d in (publication_date,effective_date):
                if date.fromisoformat(d).isoformat()!=d:
                    raise ValueError('Date ISO requise')
            c.execute('UPDATE packs SET legal_ref=?,publication_date=?,effective_date=?,reviewer=?,review_note=? WHERE id=?',(legal_ref,publication_date,effective_date,actor,note,pack_id))
        if target=='APPROVED' and actor==p['reviewer']:
            raise ValueError('Approbateur distinct du relecteur requis')
        if target=='INTEGRATED':
            if not release_ref or not re.fullmatch(r'[0-9a-f]{40}',release_ref):
                raise ValueError('SHA Git complet de release requis')
            c.execute('UPDATE packs SET release_ref=? WHERE id=?',(release_ref,pack_id))
        c.execute('UPDATE packs SET status=? WHERE id=?',(target,pack_id))
        event(c,'PACK_'+target,{'pack':pack_id,'actor':actor,'note':note,'release_ref':release_ref})
