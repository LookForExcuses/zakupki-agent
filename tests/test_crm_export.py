"""Разметка выгрузки в CRM: срок, площадка, деньги, отсев мусора."""

import json
from datetime import datetime

from zakupki.crm_export import MSK, exportar, para_lote, plataforma, prazo_iso, reg_number

ITEM = {
    "customer": "ГОСУДАРСТВЕННОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ «БОЛЬНИЦА»",
    "deadline": "20.11.2026 06:00",
    "law": "44-ФЗ",
    "name": "Поставка геодезического GNSS-планшета",
    "platform": "РТС-ТЕНДЕР",
    "price": 240000.0,
    "published": "15.11.2026",
    "reg_number": "32616579712",
    "source": "b2b",
    "source_id": "32616579712",
    "url": "https://www.b2b-center.ru/search/number/l32616579712-1/",
}


def test_prazo_vira_iso_com_fuso_de_moscou():
    # Монитор пишет «20.11.2026 06:00» без зоны; в CRM нужен момент с зоной,
    # иначе «срок завтра» на сервере в UTC наступает на три часа позже.
    assert prazo_iso("20.11.2026 06:00") == "2026-11-20T06:00:00+03:00"
    assert prazo_iso("20.11.2026") == "2026-11-20T00:00:00+03:00"


def test_prazo_desconhecido_nao_vira_data_inventada():
    assert prazo_iso(None) is None
    assert prazo_iso("") is None
    assert prazo_iso("вчера") is None
    assert prazo_iso("20/11/2026") is None


def test_plataforma_por_fonte_e_fallback():
    assert plataforma("eis") == "eis"
    assert plataforma("mos") == "easuz"
    assert plataforma("tsd", "РТС-ТЕНДЕР") == "rts"
    assert plataforma("b2b") == "drugoe"


def test_reg_number_so_digitos_e_faixa():
    assert reg_number({"reg_number": "0343200020126000390"}) == "0343200020126000390"
    assert reg_number({"reg_number": "32616579712"}) == "32616579712"
    assert reg_number({"reg_number": "№32616579712"}) == "32616579712"
    assert reg_number({"reg_number": "123"}) is None
    assert reg_number({}) is None


def test_lote_tem_os_campos_que_a_crm_espera():
    lote = para_lote(ITEM)
    assert lote is not None
    assert lote["reg_number"] == "32616579712"
    assert lote["title"] == "Поставка геодезического GNSS-планшета"
    assert lote["nmck_cents"] == 24000000  # рубли → копейки, без плавающей грязи
    assert lote["deadline"] == "2026-11-20T06:00:00+03:00"
    assert lote["customer"].startswith("ГОСУДАРСТВЕННОЕ")
    assert lote["url"].startswith("https://")
    # Исходная запись целиком: разбор спорной закупки идёт по ней.
    assert lote["raw"]["law"] == "44-ФЗ"


def test_lote_sem_numero_ou_sem_nome_nao_vai():
    assert para_lote({**ITEM, "reg_number": ""}) is None
    assert para_lote({**ITEM, "name": "  "}) is None


def test_exportar_remove_repetidos_e_vencidos():
    agora = datetime(2026, 11, 16, 12, 0, tzinfo=MSK)
    vencido = {**ITEM, "reg_number": "11111111111", "deadline": "01.01.2020 10:00"}
    repetido = {**ITEM}  # тот же номер, что и у ITEM
    novo = {**ITEM, "reg_number": "99999999999"}

    saida = exportar([ITEM, repetido, vencido, novo], agora=agora)

    numeros = [lote["reg_number"] for lote in saida]
    assert numeros == ["32616579712", "99999999999"]


def test_exportar_aceita_lote_sem_prazo():
    # Без срока закупка остаётся в списке, но напоминаний по ней не будет.
    sem_prazo = {**ITEM, "deadline": None}
    saida = exportar([sem_prazo], agora=datetime(2026, 11, 16, 12, 0, tzinfo=MSK))
    assert len(saida) == 1
    assert "deadline" not in saida[0]


def test_json_do_export_e_serializavel():
    # Команда печатает JSON в stdout — значит тело обязано быть сериализуемым:
    # Decimal или datetime в нём уронили бы весь запуск.
    corpo = json.dumps(exportar([ITEM], agora=datetime(2026, 11, 16, 12, 0, tzinfo=MSK)), ensure_ascii=False)
    assert "32616579712" in corpo
