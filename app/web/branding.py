"""Private logos: access control enforced on reads and writes, normal MFA and CSRF."""
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response, RedirectResponse
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.models import User
from app.services import branding as service
from app.web.deps import get_web_user, NotAuthorized

router = APIRouter(tags=['identité visuelle'])

@router.get('/branding/{kind}/{identifier}.png')
def image(kind:str, identifier:int, user:User=Depends(get_web_user), db:Session=Depends(get_db)):
    headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'}
    if service.scope(db,user.id,kind,identifier) is None:
        return Response(status_code=404,headers=headers)
    row=db.get(service.model(kind),identifier)
    return Response(row.png,media_type='image/png',headers=headers) if row else Response(status_code=404,headers=headers)

@router.post('/branding/{kind}/{identifier}')
def update(kind:str, identifier:int, request:Request, logo:UploadFile|None=File(None), remove:bool=Form(False), origin:str=Form('workspace'), user:User=Depends(get_web_user), db:Session=Depends(get_db)):
    from app.web.training import _session
    context=service.scope(db,user.id,kind,identifier,write=True)
    if context is None:
        raise NotAuthorized()
    _session(db,request,user)
    target='/parametres/societe' if origin=='company' else '/parametres/espaces'
    try:
        png=None if remove else service.sanitize(logo.file.read(service.MAX_BYTES+1) if logo else b'')
        service.save(db,user.id,kind,identifier,png,context)
        db.commit()
        msg='Logo retiré.' if remove else 'Logo enregistré.'
        level='success'
    except service.LogoInvalid as exc:
        db.rollback();msg=str(exc);level='error'
    from app.web.notifications import notice_redirect
    return notice_redirect(target, msg, level)
