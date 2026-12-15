"""Аккаунты: email и пароль, гостевой режим, токены сброса пароля, индексы аналитики.

Revision ID: 0002_accounts
Revises: 0001_initial
Create Date: 2026-12-15
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_accounts"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Открытый анонимный токен больше не храним
    op.drop_column("users", "token")

    op.add_column("users", sa.Column("email", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("password_hash", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("display_name", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("is_guest", sa.Boolean(), nullable=False,
                                     server_default=sa.text("TRUE")))
    op.add_column("users", sa.Column("session_version", sa.Integer(), nullable=False,
                                     server_default=sa.text("1")))
    op.add_column("users", sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False,
                                     server_default=sa.text("now()")))
    op.execute("UPDATE users SET updated_at = created_at")

    op.create_check_constraint(
        "ck_users_display_name_len", "users",
        "display_name IS NULL OR length(display_name) <= 60",
    )
    # Email уникален без учёта регистра; у гостя email пустой
    op.create_index(
        "idx_users_email", "users", [sa.text("lower(email)")],
        unique=True, postgresql_where=sa.text("email IS NOT NULL"),
    )
    # Телефон необязателен — задел под вход по телефону, Telegram, Яндекс ID, VK ID
    op.create_index(
        "idx_users_phone", "users", ["phone"],
        unique=True, postgresql_where=sa.text("phone IS NOT NULL"),
    )

    op.create_table(
        "password_reset_tokens",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.Text(), nullable=False, unique=True),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("used_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("idx_reset_tokens_user", "password_reset_tokens", ["user_id"])

    # Индекс для аналитики: выборки по типу операции и периоду
    op.create_index("idx_tx_user_type_date", "transactions", ["user_id", "type", "date"])


def downgrade() -> None:
    op.drop_index("idx_tx_user_type_date", table_name="transactions")
    op.drop_table("password_reset_tokens")
    op.drop_index("idx_users_phone", table_name="users")
    op.drop_index("idx_users_email", table_name="users")
    op.drop_constraint("ck_users_display_name_len", "users", type_="check")
    op.drop_column("users", "updated_at")
    op.drop_column("users", "session_version")
    op.drop_column("users", "is_guest")
    op.drop_column("users", "display_name")
    op.drop_column("users", "password_hash")
    op.drop_column("users", "email")
    op.add_column("users", sa.Column("token", sa.Text(), nullable=True))
