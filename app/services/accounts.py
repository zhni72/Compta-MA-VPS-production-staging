"""Plan CGNC commun et extensions privées. Numéro/ancre historique préservés."""
from __future__ import annotations
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from app.models import Account, Company
from app.models.workspace import CompanyAccount


class InvalidAccountNumber(ValueError):
    pass


def account_label():
    return case((Account.is_standard.is_(True), Account.label), else_=CompanyAccount.label)


def account_query(company_id: int):
    """Projection non mutable: aucune métadonnée d'une autre société."""
    if company_id is None:
        raise ValueError('Dossier requis')
    return select(Account.id, Account.number, Account.account_class,
                  account_label().label('label'),
                  case((Account.is_standard.is_(True), Account.is_collectif), else_=CompanyAccount.is_collectif).label('is_collectif'),
                  case((Account.is_standard.is_(True), Account.is_active), else_=CompanyAccount.is_active).label('is_active')).outerjoin(
        CompanyAccount, (CompanyAccount.account_id == Account.id) & (CompanyAccount.company_id == company_id)).where(
        Account.is_standard.is_(True) | CompanyAccount.account_id.is_not(None))


def find_account(db: Session, number: str, *, company_id: int):
    return db.execute(account_query(company_id).where(Account.number == str(number).strip())).one_or_none()


def validate_account_number(number: str) -> str:
    number = str(number).strip()
    if not number.isascii() or not number.isdigit() or not 4 <= len(number) <= 12:
        raise InvalidAccountNumber('Numéro de compte invalide (4 à 12 chiffres)')
    return number


def ensure_account(db: Session, number: str, label: str | None = None, is_collectif: bool = False, *, company_id: int):
    number = validate_account_number(number)
    if db.get(Company, company_id) is None:
        raise ValueError('Dossier inconnu')
    db.flush()
    account = find_account(db, number, company_id=company_id)
    if account is not None:
        return account
    dialect = db.get_bind().dialect.name
    insert = {'postgresql': pg_insert, 'sqlite': sqlite_insert}.get(dialect)
    if insert is None:
        raise RuntimeError('SGBD non qualifié')
    # Les deux INSERT sont atomiques dans la transaction appelante. Un numéro
    # déjà présent dans un autre dossier n'expose jamais son libellé.
    db.execute(insert(Account).values(number=number, label='Compte privé', account_class=int(number[0]),
        is_standard=False, is_collectif=False, is_active=True).on_conflict_do_nothing(index_elements=['number']))
    anchor = db.execute(select(Account.id, Account.is_standard).where(Account.number == number)).one()
    if not anchor.is_standard:
        db.execute(insert(CompanyAccount).values(company_id=company_id, account_id=anchor.id,
            label=(label or f'Compte {number}')[:180], is_collectif=is_collectif, is_active=True).on_conflict_do_nothing(index_elements=['company_id','account_id']))
    return find_account(db, number, company_id=company_id)


def count_accounts(db: Session, prefix: str | None = None, *, company_id: int) -> int:
    stmt = account_query(company_id)
    if prefix:
        stmt = stmt.where(Account.number.like(f'{prefix}%'))
    return db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
