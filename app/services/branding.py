"""Scoped, bounded raster branding; no SVG, URLs, filenames or external references."""
from io import BytesIO
from hashlib import sha256
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from app.core.config import settings
from app.core.audit import log_action
from app.core.workspace_policy import accessible_company_ids, can_access, is_platform_admin
from app.models import Company
from app.models.workspace import Organization, OrganizationLogo, CompanyLogo
from app.models.training import TrainingSpace
from app.services.workspace_admin import may_administer_organization

MAX_BYTES = 1024 * 1024
MAX_SIDE = 2048

class LogoInvalid(ValueError):
    pass


def sanitize(raw):
    if not raw or len(raw) > MAX_BYTES:
        raise LogoInvalid('Choisissez une image PNG ou JPEG de 1 Mio maximum.')
    try:
        with Image.open(BytesIO(raw)) as im:
            if im.format not in ('PNG', 'JPEG') or getattr(im, 'n_frames', 1) != 1:
                raise LogoInvalid('Formats autorisés : PNG ou JPEG non animé.')
            if min(im.size) <= 0 or max(im.size) > MAX_SIDE:
                raise LogoInvalid('Dimensions maximales : 2048 × 2048 pixels.')
            im.load()
            transformed = ImageOps.exif_transpose(im).convert('RGBA')
            transformed.thumbnail((512, 512), Image.Resampling.LANCZOS)
            # Re-create pixel-only image, discard all source metadata.
            clean = Image.frombytes('RGBA', transformed.size, transformed.tobytes())
            out = BytesIO(); clean.save(out, format='PNG', optimize=True)
            result = out.getvalue()
            if len(result) > MAX_BYTES:
                raise LogoInvalid('Image trop volumineuse après traitement.')
            return result
    except LogoInvalid:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise LogoInvalid('Image illisible ou invalide.') from exc


def scope(db, actor_id, kind, identifier, *, write=False):
    """Deny archived, unrelated, legacy, training and LIVE mutation scope."""
    if write and not (settings.is_demo or settings.environment == 'test'):
        return None
    if kind == 'organization':
        organization_id = identifier
        company = None
    elif kind == 'company':
        company = db.get(Company, identifier, populate_existing=True)
        if not company or not company.is_active:
            return None
        if db.scalar(select(TrainingSpace.id).where(TrainingSpace.company_id == identifier)) is not None:
            return None
        organization_id = company.organization_id
    else:
        return None
    query = select(Organization).where(Organization.id == organization_id).execution_options(populate_existing=True)
    if write:
        query = query.with_for_update()
    org = db.scalar(query)
    if not org or not org.is_active or org.kind not in ('enterprise', 'cabinet'):
        return None
    if company is not None and write:
        db.refresh(company)
        if not company.is_active or company.organization_id != org.id:
            return None
    managed = may_administer_organization(db, actor_id, org.id)
    if write:
        permitted = managed or (company is not None and can_access(db, actor_id, company.id, 'ADMIN', 'EXPERT_COMPTABLE'))
    elif company is not None:
        permitted = managed or company.id in accessible_company_ids(db, actor_id)
    else:
        permitted = managed or bool(db.scalar(select(Company.id).where(Company.organization_id == org.id, Company.id.in_(accessible_company_ids(db, actor_id))).limit(1)))
    return (org, company) if permitted else None


def model(kind):
    return OrganizationLogo if kind == 'organization' else CompanyLogo


def save(db, actor_id, kind, identifier, png, context):
    org, company = context
    cls = model(kind)
    row = db.get(cls, identifier)
    old_hash = sha256(row.png).hexdigest() if row else None
    if png is None:
        if row is not None:
            db.delete(row)
    elif row is not None:
        row.png = png
    else:
        db.add(cls(**{('organization_id' if kind == 'organization' else 'company_id'): identifier, 'png': png}))
    log_action(db, 'BRANDING_UPDATED' if png else 'BRANDING_REMOVED', cls.__name__, identifier, user_id=actor_id, company_id=company.id if company else None, organization_id=org.id, payload={'before_sha256':old_hash, 'after_sha256':sha256(png).hexdigest() if png else None})
