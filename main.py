import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from auth import (
    authenticate_user,
    create_access_token,
    get_current_user,
    hash_password,
    require_paid_user,
)
from db import get_connection, init_db
from payments import CheckoutConfigError, criar_checkout, process_stripe_event
from schemas import (
    CheckoutResponse,
    DashboardResponse,
    InsightCard,
    LoginRequest,
    MarketSnapshotResponse,
    MarketTickRequest,
    RegisterRequest,
    SchedulerStartRequest,
    SchedulerStatusResponse,
    TokenResponse,
    TradeResponse,
    TradingBotConfigRequest,
    TradingBotResponse,
    TradingCycleResponse,
    TradingOverviewResponse,
    UserResponse,
)
from trading import (
    get_latest_snapshot,
    get_scheduler_status,
    get_trading_bot,
    list_trades,
    run_trading_cycle,
    save_market_snapshot,
    serialize_scheduler,
    serialize_snapshot,
    serialize_trade,
    start_scheduler,
    stop_scheduler,
    upsert_trading_bot,
)


load_dotenv()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Trading AI Backend",
    version="4.0.0",
    description="Backend para autenticacao, pagamentos, dashboard e robo trader automatico.",
    lifespan=lifespan,
)

BASE_DIR = Path(__file__).resolve().parent

allowed_origins = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "*").split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def serialize_user(user) -> UserResponse:
    return UserResponse(
        id=user["id"],
        full_name=user["full_name"],
        email=user["email"],
        has_paid_access=bool(user["has_paid_access"]),
        created_at=user["created_at"],
        access_activated_at=user["access_activated_at"],
    )


def serialize_bot(bot) -> TradingBotResponse:
    return TradingBotResponse(
        id=bot["id"],
        symbol=bot["symbol"],
        timeframe=bot["timeframe"],
        mode=bot["mode"],
        status=bot["status"],
        auto_trading_enabled=bool(bot["auto_trading_enabled"]),
        capital_per_trade=bot["capital_per_trade"],
        stop_loss_pct=bot["stop_loss_pct"],
        take_profit_pct=bot["take_profit_pct"],
        max_open_positions=bot["max_open_positions"],
        polling_interval_seconds=bot["polling_interval_seconds"],
        ai_provider=bot["ai_provider"],
        broker_provider=bot["broker_provider"],
        last_signal=bot["last_signal"],
        last_signal_reason=bot["last_signal_reason"],
        last_market_price=bot["last_market_price"],
        updated_at=bot["updated_at"],
    )


@app.get("/")
def root():
    return {
        "name": "Trading AI Backend",
        "status": "online",
        "product": "Robo trader com IA, pagamentos e entradas/saidas automaticas.",
    }


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/app")
def app_dashboard():
    return FileResponse(BASE_DIR / "static" / "app.html")


@app.post("/auth/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest):
    with get_connection() as conn:
        existing_user = conn.execute(
            "SELECT id FROM users WHERE email = ?",
            (payload.email.lower(),),
        ).fetchone()

        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ja existe uma conta com este email.",
            )

        cursor = conn.execute(
            """
            INSERT INTO users (email, full_name, password_hash)
            VALUES (?, ?, ?)
            """,
            (
                payload.email.lower(),
                payload.full_name,
                hash_password(payload.password),
            ),
        )
        user_id = cursor.lastrowid
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    return serialize_user(user)


@app.post("/auth/login", response_model=TokenResponse)
def login(payload: LoginRequest):
    user = authenticate_user(payload.email, payload.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Email ou senha invalidos.",
        )

    token = create_access_token({"sub": str(user["id"])})
    return TokenResponse(access_token=token)


@app.get("/auth/me", response_model=UserResponse)
def me(current_user=Depends(get_current_user)):
    return serialize_user(current_user)


@app.post("/billing/checkout", response_model=CheckoutResponse)
def billing_checkout(current_user=Depends(get_current_user)):
    if current_user["has_paid_access"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Sua assinatura ja esta ativa.",
        )

    try:
        url = criar_checkout(current_user)
    except CheckoutConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail="Nao foi possivel criar a sessao de pagamento.",
        ) from exc

    return CheckoutResponse(url=url)


@app.post("/webhooks/stripe")
async def stripe_webhook(
    request: Request,
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
):
    payload = await request.body()
    try:
        return process_stripe_event(payload, stripe_signature)
    except CheckoutConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail="Falha ao processar o webhook da Stripe.",
        ) from exc


@app.get("/dashboard/overview", response_model=DashboardResponse)
def dashboard_overview(current_user=Depends(require_paid_user)):
    bot = get_trading_bot(current_user["id"])
    insights = [
        InsightCard(
            title="Entradas automaticas",
            description="O robo pode abrir posicoes quando tendencia, confianca da IA e volatilidade ficam alinhadas.",
            tone="info",
        ),
        InsightCard(
            title="Saidas automaticas",
            description="Cada trade nasce com stop loss e take profit para proteger o capital sem depender de emocao.",
            tone="success",
        ),
        InsightCard(
            title="Motor plugavel",
            description="Voce pode usar regras locais ou um provider externo de IA e corretora por webhook.",
            tone="warning",
        ),
    ]

    return DashboardResponse(
        user_name=current_user["full_name"],
        access_status="ativo",
        plan_name="Premium IA Trader",
        robot_status=bot["status"] if bot else "aguardando configuracao",
        analyses_today=24,
        monitored_markets=18,
        risk_reduction_score="23%",
        win_rate_estimate="68%",
        insights=insights,
    )


@app.get("/dashboard/preview")
def dashboard_preview(current_user=Depends(get_current_user)):
    bot = get_trading_bot(current_user["id"])
    return {
        "user_name": current_user["full_name"],
        "access_status": "ativo" if current_user["has_paid_access"] else "aguardando pagamento",
        "bot_status": bot["status"] if bot else "nao configurado",
        "message": (
            "Seu dashboard profissional sera liberado automaticamente apos a confirmacao do pagamento."
            if not current_user["has_paid_access"]
            else "Seu acesso completo ao painel profissional esta ativo."
        ),
    }


@app.post("/trading/bot", response_model=TradingBotResponse)
def configure_trading_bot(
    payload: TradingBotConfigRequest,
    current_user=Depends(require_paid_user),
):
    bot = upsert_trading_bot(current_user["id"], payload)
    return serialize_bot(bot)


@app.get("/trading/bot", response_model=TradingBotResponse)
def get_bot(current_user=Depends(require_paid_user)):
    bot = get_trading_bot(current_user["id"])
    if not bot:
        raise HTTPException(status_code=404, detail="Robo ainda nao configurado.")
    return serialize_bot(bot)


@app.post("/trading/market-snapshot", response_model=MarketSnapshotResponse)
def trading_market_snapshot(
    payload: MarketTickRequest,
    current_user=Depends(require_paid_user),
):
    bot = get_trading_bot(current_user["id"])
    if not bot:
        raise HTTPException(status_code=404, detail="Robo ainda nao configurado.")
    snapshot = save_market_snapshot(current_user["id"], bot["id"], bot, payload)
    return MarketSnapshotResponse(**serialize_snapshot(snapshot))


@app.post("/trading/run-cycle", response_model=TradingCycleResponse)
def trading_run_cycle(
    payload: MarketTickRequest | None = None,
    current_user=Depends(require_paid_user),
):
    result = run_trading_cycle(current_user["id"], payload)
    return TradingCycleResponse(**result)


@app.post("/trading/scheduler/start", response_model=SchedulerStatusResponse)
async def trading_scheduler_start(
    payload: SchedulerStartRequest,
    current_user=Depends(require_paid_user),
):
    bot = get_trading_bot(current_user["id"])
    if not bot:
        raise HTTPException(status_code=404, detail="Robo ainda nao configurado.")

    with get_connection() as conn:
        conn.execute(
            """
            UPDATE trading_bots
            SET polling_interval_seconds = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (payload.polling_interval_seconds, bot["id"]),
        )

    status_data = start_scheduler(current_user["id"], asyncio.get_running_loop())
    return SchedulerStatusResponse(**status_data)


@app.post("/trading/scheduler/stop", response_model=SchedulerStatusResponse)
def trading_scheduler_stop(current_user=Depends(require_paid_user)):
    status_data = stop_scheduler(current_user["id"])
    return SchedulerStatusResponse(**status_data)


@app.get("/trading/scheduler/status", response_model=SchedulerStatusResponse)
def trading_scheduler_status(current_user=Depends(require_paid_user)):
    bot = get_trading_bot(current_user["id"])
    if not bot:
        raise HTTPException(status_code=404, detail="Robo ainda nao configurado.")
    scheduler = serialize_scheduler(get_scheduler_status(bot["id"]))
    if not scheduler:
        scheduler = {
            "is_running": False,
            "polling_interval_seconds": bot["polling_interval_seconds"],
            "last_run_at": None,
            "next_run_at": None,
            "last_error": None,
        }
    return SchedulerStatusResponse(**scheduler)


@app.get("/trading/overview", response_model=TradingOverviewResponse)
def trading_overview(current_user=Depends(require_paid_user)):
    bot = get_trading_bot(current_user["id"])
    if not bot:
        raise HTTPException(status_code=404, detail="Robo ainda nao configurado.")

    open_trades = [TradeResponse(**serialize_trade(row)) for row in list_trades(current_user["id"], "open")]
    recent_closed = [TradeResponse(**serialize_trade(row)) for row in list_trades(current_user["id"], "closed")[:10]]
    latest_snapshot = serialize_snapshot(get_latest_snapshot(current_user["id"], bot["id"]))
    scheduler = serialize_scheduler(get_scheduler_status(bot["id"]))

    return TradingOverviewResponse(
        bot=serialize_bot(bot),
        open_trades=open_trades,
        recent_closed_trades=recent_closed,
        latest_snapshot=MarketSnapshotResponse(**latest_snapshot) if latest_snapshot else None,
        scheduler=SchedulerStatusResponse(**scheduler) if scheduler else None,
    )


@app.get("/sucesso")
def sucesso():
    return {
        "status": "Pagamento aprovado",
        "next_step": "A Stripe enviara o webhook e o acesso sera liberado automaticamente.",
    }


@app.get("/cancelado")
def cancelado():
    return {"status": "Pagamento cancelado"}
