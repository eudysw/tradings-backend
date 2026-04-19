# Trading AI Backend

Backend em FastAPI para vender acesso ao seu robo trader com IA.

## O que esta pronto

- cadastro de usuario
- login com token JWT
- checkout Stripe vinculado ao usuario logado
- liberacao automatica de acesso via webhook
- dashboard protegido para assinantes
- banco SQLite para guardar usuarios, trades e snapshots
- interface web inicial em `/app`
- robo com entradas e saidas automaticas
- scheduler em background para rodar o ciclo sozinho
- providers plugaveis para IA e corretora via webhook

## Fluxo do produto

1. O usuario cria conta em `/auth/register`
2. Faz login em `/auth/login`
3. Abre o checkout em `/billing/checkout`
4. A Stripe confirma o pagamento em `/webhooks/stripe`
5. O acesso premium e liberado automaticamente
6. O usuario configura o robo em `/trading/bot`
7. O backend recebe snapshots em `/trading/market-snapshot`
8. O scheduler chama o ciclo do robo automaticamente
9. O sistema abre e fecha trades conforme sinal, stop e take profit

## Variaveis de ambiente

Copie `.env.example` para `.env` e preencha:

- `STRIPE_KEY`
- `STRIPE_PRICE_ID`
- `STRIPE_WEBHOOK_SECRET`
- `APP_BASE_URL`
- `JWT_SECRET`
- `ACCESS_TOKEN_EXPIRE_MINUTES`
- `CORS_ORIGINS`
- `DATABASE_PATH`
- `LIVE_TRADING_ENABLED`
- `AI_SIGNAL_WEBHOOK_URL`
- `BROKER_ORDER_WEBHOOK_URL`

## Instalar dependencias

```bash
pip install -r requirements.txt
```

## Rodar localmente

```bash
uvicorn main:app --reload
```

## Endpoints principais

- `POST /auth/register`
- `POST /auth/login`
- `GET /auth/me`
- `POST /billing/checkout`
- `POST /webhooks/stripe`
- `GET /dashboard/preview`
- `GET /dashboard/overview`
- `POST /trading/bot`
- `GET /trading/bot`
- `POST /trading/market-snapshot`
- `POST /trading/run-cycle`
- `POST /trading/scheduler/start`
- `POST /trading/scheduler/stop`
- `GET /trading/scheduler/status`
- `GET /trading/overview`
- `GET /app`

## Providers do robo

### IA

- `ai_provider=rules`: usa regras locais ja prontas
- `ai_provider=webhook`: envia o snapshot para `AI_SIGNAL_WEBHOOK_URL`

Resposta esperada do provider de IA:

```json
{
  "signal": "buy",
  "action": "open_position",
  "reason": "Tendencia confirmada"
}
```

### Corretora

- `broker_provider=paper`: simulacao
- `broker_provider=webhook`: envia abertura e fechamento para `BROKER_ORDER_WEBHOOK_URL`

Contratos completos:

- `docs/webhook-contracts.md`

## Publicar online

Voce pode subir esse backend no Render, Railway ou Fly.io.

Start command:

```bash
uvicorn main:app --host 0.0.0.0 --port $PORT
```

Arquivos de deploy incluidos:

- `render.yaml`
- `Procfile`

## Observacao importante

O projeto ja esta preparado para modo live, mas deixe `LIVE_TRADING_ENABLED=false` ate validar:

- qualidade do sinal
- feed de mercado real
- integracao da corretora
- controle de risco
- logs e alertas de falha
