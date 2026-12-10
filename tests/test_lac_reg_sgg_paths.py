import json
import pytest
from regulatory.sgg import parse_rows, HOST

BASE='https://'+HOST

def rows(*paths):
    return json.dumps([{'BoUrl':p} for p in paths])

@pytest.mark.parametrize('historical',[
    '/BO/bo_fr/2021/BO_7049-bis_Fr.pdf',
    '/BO/boconv_fr/2018/ECI_1_fr.pdf',
    '/BO/boconv_ar/2020/ECI_4_ar.pdf',
    '/BO/bo_ar/2021/BO_7049-bis_Ar.pdf',
    '/Portals/0/BO/2021/BO_6996_Fr.pdf',
    '/BO/FR/2873/2024/BO_1_Fr.pdf',
    BASE+'//BO/AR/3111/2022/BO_7060_Ar.pdf',
    '/Portals/0/BO/archives/1912/BO_1.pdf',
    'http://'+HOST+'/Portals/0/BO/2021/BO_6996_Fr.pdf',
])
def test_archive_does_not_block_recent(historical):
    current='/BO/FR/2873/2026/BO_7562_Fr.pdf'
    assert parse_rows(rows(historical,current))=={BASE+current}

@pytest.mark.parametrize('current',[
    '/BO/FR/2873/2026/BO_7562_Fr.pdf',
    '/BO/bo_fr/2025/BO_1_Fr.pdf',
    '/BO/boconv_ar/2027/ECI_1_Ar.pdf',
    '/Portals/0/BO/2025/BO_1.pdf',
])
def test_explicit_current_layout(current):
    assert parse_rows(rows(current))=={BASE+current}

def test_double_slash_same_origin():
    current='/BO/AR/3111/2026/BO_7567-bis_Ar.pdf'
    assert parse_rows(rows(BASE+'/'+current,BASE+current))=={BASE+current}

@pytest.mark.parametrize('unsafe',[
    'https://evil.test/BO/bo_fr/2021/BO_1.pdf',
    BASE+'/BO/bo_fr/2021/BO_1.pdf?x=1',
    BASE+'/BO/bo_fr/2021/BO_1.pdf#x',
    BASE+'/BO/bo_fr/2021/%2e%2e/BO_1.pdf',
    BASE+'/BO/bo_fr/2021/BO%2f1.pdf',
    BASE+'/BO/bo_fr/2021/BO%255c1.pdf',
    BASE+'/BO/unknown/2026/BO_1.pdf',
    BASE+'/BO/unknown/BO_1.pdf',
    '/BO/bo_fr/2021/../2026/BO_1.pdf',
])
def test_unknown_or_unsafe_is_not_silently_ignored(unsafe):
    with pytest.raises(ValueError): parse_rows(rows('/BO/FR/2873/2026/BO_7562_Fr.pdf',unsafe))

def test_unknown_report_aggregates():
    with pytest.raises(ValueError,match=r'2 chemin\(s\) non classable'):
        parse_rows(rows('/BO/FR/2873/2026/BO_7562_Fr.pdf','/BO/unknown/BO_1.pdf','/BO/unknown/2026/BO_2.pdf'))

def test_historical_only_remains_hold():
    with pytest.raises(ValueError,match='couverture'):
        parse_rows(rows('/BO/bo_fr/2021/BO_7049-bis_Fr.pdf'))
