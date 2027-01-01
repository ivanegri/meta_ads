#!/usr/bin/env python3
"""
test_webhook.py — Simula requisições do Meta webhook para testes locais.
Execute: python tests/test_webhook.py
"""
import hashlib
import hmac
import json
import os
import re
import sys

from dotenv import load_dotenv
import httpx

load_dotenv()

BASE_URL = os.getenv("TEST_BASE_URL", "http://localhost:8000")
VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "seu_token_secreto_aqui")
APP_SECRET = os.getenv("META_APP_SECRET", "")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")


def _sign_body(body: bytes) -> dict:
    if not APP_SECRET:
        return {}
    sig = hmac.new(APP_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={sig}"}


def test_verification():
    """Testa o GET /webhook (verificação da Meta)."""
    print("🔍 Testando verificação do webhook...")
    resp = httpx.get(f"{BASE_URL}/webhook", params={
        "hub.mode": "subscribe",
        "hub.verify_token": VERIFY_TOKEN,
        "hub.challenge": "CHALLENGE_12345",
    })
    assert resp.status_code == 200, f"Esperado 200, recebido {resp.status_code}"
    assert resp.text == "CHALLENGE_12345", f"Challenge errado: {resp.text}"
    print("  ✓ Verificação OK\n")


def test_invalid_token():
    """Testa que um token inválido retorna 403."""
    print("🔒 Testando token inválido...")
    resp = httpx.get(f"{BASE_URL}/webhook", params={
        "hub.mode": "subscribe",
        "hub.verify_token": "token_errado",
        "hub.challenge": "CHALLENGE_99999",
    })
    assert resp.status_code == 403, f"Esperado 403, recebido {resp.status_code}"
    print("  ✓ Bloqueio de token inválido OK\n")


def test_unsigned_webhook_blocked():
    """Quando META_APP_SECRET está configurado, POST sem assinatura deve retornar 403."""
    if not APP_SECRET:
        print("⏭️  Pulando teste de assinatura ausente (META_APP_SECRET não definido)\n")
        return
    print("🛡️  Testando bloqueio de POST /webhook sem assinatura...")
    resp = httpx.post(f"{BASE_URL}/webhook", json={"object": "page", "entry": []})
    assert resp.status_code == 403, f"Esperado 403, recebido {resp.status_code}"
    print("  ✓ Bloqueio de webhook sem assinatura OK\n")


def test_receive_lead():
    """Simula um POST do Meta com um evento de novo lead (assinado com HMAC quando configurado)."""
    print("📥 Simulando recebimento de lead...")
    payload = {
        "object": "page",
        "entry": [
            {
                "id": "111222333444555",  # page_id
                "time": 1700000000,
                "changes": [
                    {
                        "field": "leadgen",
                        "value": {
                            "leadgen_id": "TEST_LEAD_ID_001",
                            "form_id": "FORM_ID_TEST_001",
                            "page_id": "111222333444555",
                            "created_time": 1700000000,
                        }
                    }
                ]
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", **_sign_body(body)}
    resp = httpx.post(f"{BASE_URL}/webhook", content=body, headers=headers)
    print(f"  Status: {resp.status_code}")
    print(f"  Resposta: {resp.text}")
    assert resp.status_code == 200
    print("  ✓ Lead recebido OK\n")


def test_api_list_leads():
    """Testa que /api/leads exige login e retorna leads após autenticação."""
    print("📋 Testando proteção e listagem em /api/leads...")
    unauth = httpx.get(f"{BASE_URL}/api/leads")
    assert unauth.status_code == 401, f"Esperado 401 sem login, recebido {unauth.status_code}"
    print("  ✓ Bloqueio sem autenticação (401) OK")

    if not ADMIN_PASSWORD:
        print("  ⏭️  ADMIN_PASSWORD não definido; pulando teste autenticado.\n")
        return

    with httpx.Client(base_url=BASE_URL) as client:
        login_get = client.get("/login")
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_get.text)
        assert match, "CSRF token não encontrado na página /login"
        login_post = client.post(
            "/login",
            data={
                "username": ADMIN_USERNAME,
                "password": ADMIN_PASSWORD,
                "csrf_token": match.group(1),
                "next": "/",
            },
            follow_redirects=False,
        )
        assert login_post.status_code == 303, f"Falha no login: {login_post.status_code}"

        resp = client.get("/api/leads")
        assert resp.status_code == 200, f"Esperado 200 autenticado, recebido {resp.status_code}"
        data = resp.json()
        print(f"  Total de leads no banco: {data['total']}")
        if data["results"]:
            print(f"  Último lead: {json.dumps(data['results'][0], indent=2, ensure_ascii=False)}")
        print("  ✓ API de leads autenticada OK\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  Meta Leads Hub — Testes de Webhook e Segurança")
    print("=" * 50 + "\n")
    try:
        test_verification()
        test_invalid_token()
        test_unsigned_webhook_blocked()
        test_receive_lead()
        test_api_list_leads()
        print("🎉 Todos os testes passaram!")
    except AssertionError as e:
        print(f"\n❌ Falha: {e}")
        sys.exit(1)
    except httpx.ConnectError:
        print("\n⚠️  Servidor não está rodando. Inicie com: uvicorn main:app --reload")
        sys.exit(1)
