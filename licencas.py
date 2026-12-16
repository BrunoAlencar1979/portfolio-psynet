import os
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

try:
    from flask import g, has_app_context
except ImportError:
    g = None

    def has_app_context():
        return False

try:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import ThreadedConnectionPool
except ImportError:
    psycopg2 = None
    ThreadedConnectionPool = None

FUSO_BR = timezone(timedelta(hours=-3))
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
LICENCAS_DB_PATH = os.path.join(BASE_DIR, "psynet_licencas.db")
LICENCAS_DATABASE_URL = (
    os.environ.get("LICENCAS_DATABASE_URL")
    or os.environ.get("DATABASE_URL")
    or ""
).strip()

_LIC_POOL = None
_LIC_POOL_LOCK = threading.Lock()
_LIC_INIT_DONE = False


def usa_postgres() -> bool:
    return bool(LICENCAS_DATABASE_URL)


def hoje_br():
    return datetime.now(FUSO_BR).date()


def agora_br_str():
    return datetime.now(FUSO_BR).strftime("%Y-%m-%d %H:%M:%S")


def _get_lic_pool():
    global _LIC_POOL
    if not psycopg2 or not ThreadedConnectionPool:
        raise RuntimeError("Instale psycopg2-binary para usar PostgreSQL.")
    if _LIC_POOL is None:
        with _LIC_POOL_LOCK:
            if _LIC_POOL is None:
                _LIC_POOL = ThreadedConnectionPool(
                    1,
                    6,
                    LICENCAS_DATABASE_URL,
                    sslmode="require",
                    connect_timeout=3,
                    options="-c statement_timeout=5000",
                )
    return _LIC_POOL


class _PgCursorWrapper:
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None

    def execute(self, sql: str, params=()):
        s = sql.replace("?", "%s")
        try:
            if s.lstrip().upper().startswith("INSERT INTO") and "RETURNING" not in s.upper():
                self._cur.execute(s.rstrip(";") + " RETURNING id", params or ())
                row = self._cur.fetchone()
                self.lastrowid = row["id"] if row else None
                return self
            self._cur.execute(s, params or ())
            return self
        finally:
            pass

    def fetchone(self):
        try:
            return self._cur.fetchone()
        finally:
            self._close_cursor()

    def fetchall(self):
        try:
            return self._cur.fetchall()
        finally:
            self._close_cursor()

    def _close_cursor(self):
        try:
            if not self._cur.closed:
                self._cur.close()
        except Exception:
            pass

    @property
    def rowcount(self):
        rc = self._cur.rowcount
        self._close_cursor()
        return rc


class _PgConnWrapper:
    def __init__(self, conn, pool=None, managed_by_g=False):
        self._conn = conn
        self._pool = pool
        self._managed_by_g = managed_by_g
        self._closed = False

    def cursor(self):
        return _PgCursorWrapper(self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))

    def execute(self, sql: str, params=()):
        return self.cursor().execute(sql, params)

    def commit(self):
        if not self._closed:
            try:
                self._conn.commit()
            except Exception:
                pass

    def rollback(self):
        if not self._closed:
            try:
                self._conn.rollback()
            except Exception:
                pass

    def release(self):
        if self._closed:
            return
        self._closed = True
        try:
            if not self._conn.closed:
                self._conn.rollback()
        except Exception:
            pass
        if self._pool is not None:
            try:
                self._pool.putconn(self._conn)
                return
            except Exception:
                pass
        try:
            self._conn.close()
        except Exception:
            pass

    def close(self):
        if self._managed_by_g:
            return
        self.release()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        if not self._managed_by_g:
            self.release()


def fechar_lic_db_requisicao(exception=None):
    if has_app_context() and hasattr(g, "_lic_db_conn"):
        conn = g.pop("_lic_db_conn")
        if exception:
            conn.rollback()
        else:
            conn.commit()
        conn.release()


def get_lic_db():
    if usa_postgres():
        if has_app_context():
            existente = getattr(g, "_lic_db_conn", None)
            if existente is not None and not existente._closed and not existente._conn.closed:
                return existente
            pool = _get_lic_pool()
            raw_conn = pool.getconn()
            wrapped = _PgConnWrapper(raw_conn, pool=pool, managed_by_g=True)
            g._lic_db_conn = wrapped
            return wrapped

        pool = _get_lic_pool()
        raw_conn = pool.getconn()
        return _PgConnWrapper(raw_conn, pool=pool, managed_by_g=False)

    conn = sqlite3.connect(LICENCAS_DB_PATH, timeout=3)
    conn.row_factory = sqlite3.Row
    return conn


def init_licencas_db(force: bool = False):
    global _LIC_INIT_DONE
    if _LIC_INIT_DONE and not force:
        return

    with _LIC_POOL_LOCK:
        if _LIC_INIT_DONE and not force:
            return

        pk_col = "SERIAL PRIMARY KEY" if usa_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
        conn = None
        try:
            conn = get_lic_db()
            with conn:
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS licencas (
                        id {pk_col},
                        projeto TEXT NOT NULL,
                        cliente_nome TEXT NOT NULL,
                        cliente_whatsapp TEXT DEFAULT '',
                        chave_licenca TEXT NOT NULL UNIQUE,
                        plano TEXT NOT NULL DEFAULT 'PRO',
                        status TEXT NOT NULL DEFAULT 'teste',
                        data_expiracao TEXT NOT NULL,
                        observacoes TEXT DEFAULT '',
                        criado_em TEXT NOT NULL,
                        atualizado_em TEXT NOT NULL
                    )
                    """
                )

                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS pagamentos_pendentes (
                        id {pk_col},
                        chave_licenca TEXT NOT NULL,
                        projeto TEXT NOT NULL DEFAULT 'distribuidora_pdv',
                        cliente_nome TEXT NOT NULL DEFAULT '',
                        cliente_whatsapp TEXT NOT NULL DEFAULT '',
                        valor REAL NOT NULL DEFAULT 89.90,
                        txid TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'pendente',
                        criado_em TEXT NOT NULL,
                        resolvido_em TEXT
                    )
                    """
                )

                total = conn.execute("SELECT COUNT(*) AS cnt FROM licencas").fetchone()
                qtd = total["cnt"] if usa_postgres() else total[0]
                if qtd == 0:
                    exp_teste = (hoje_br() + timedelta(days=7)).strftime("%Y-%m-%d")
                    agora = agora_br_str()
                    conn.execute(
                        """
                        INSERT INTO licencas (
                            projeto, cliente_nome, cliente_whatsapp, chave_licenca,
                            plano, status, data_expiracao, observacoes, criado_em, atualizado_em
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "distribuidora_pdv",
                            "Exemplo - Distribuidora Demo",
                            "5527999999999",
                            "PSY-DIST-DEMO07",
                            "PRO",
                            "teste",
                            exp_teste,
                            "Chave inicial de demonstração (7 dias)",
                            agora,
                            agora,
                        ),
                    )
            _LIC_INIT_DONE = True
        except Exception as e:
            print(f"Aviso init_licencas_db: {e}")
        finally:
            if conn is not None:
                if isinstance(conn, _PgConnWrapper) and not conn._managed_by_g:
                    conn.release()
                elif not usa_postgres():
                    try:
                        conn.close()
                    except Exception:
                        pass


def gerar_chave_licenca(projeto: str) -> str:
    prefixo = re.sub(r"[^A-Z0-9]", "", (projeto or "SYS").upper())[:4] or "SYS"
    bloco1 = secrets.token_hex(2).upper()
    bloco2 = secrets.token_hex(2).upper()
    return f"PSY-{prefixo}-{bloco1}-{bloco2}"


def normalizar_fone(fone: str) -> str:
    digitos = re.sub(r"\D", "", fone or "")
    if len(digitos) in (10, 11):
        return "55" + digitos
    return digitos


def avaliar_linha_licenca(row_dict: dict) -> dict:
    status_raw = (row_dict.get("status") or "bloqueada").strip().lower()
    exp_str = (row_dict.get("data_expiracao") or "").strip()[:10]
    hoje = hoje_br()

    dias_restantes = None
    expirada = True

    if exp_str:
        try:
            data_exp = datetime.strptime(exp_str, "%Y-%m-%d").date()
            dias_restantes = (data_exp - hoje).days
            expirada = dias_restantes < 0
        except ValueError:
            expirada = True

    if status_raw == "bloqueada":
        status_efetivo = "bloqueada"
        valida = False
    elif expirada:
        status_efetivo = "vencida"
        valida = False
    else:
        status_efetivo = status_raw if status_raw in ("ativa", "teste") else "ativa"
        valida = True

    item = dict(row_dict)
    item["status_efetivo"] = status_efetivo
    item["dias_restantes"] = dias_restantes
    item["valida"] = valida
    return item


def listar_licencas(projeto: str = "", status: str = "", busca: str = ""):
    projetos_padrao = ["agenda_creche", "distribuidora_pdv", "psynet_erp", "whatsapp_bot"]
    resumo_vazio = {
        "total": 0,
        "ativas": 0,
        "teste": 0,
        "bloqueadas": 0,
        "vencidas": 0,
    }

    try:
        init_licencas_db()
        query = "SELECT * FROM licencas WHERE 1=1"
        params = []

        if projeto and projeto != "TODOS":
            query += " AND LOWER(projeto) = LOWER(?)"
            params.append(projeto.strip())

        if busca and busca.strip():
            termo = f"%{busca.strip()}%"
            query += " AND (cliente_nome LIKE ? OR chave_licenca LIKE ? OR projeto LIKE ? OR cliente_whatsapp LIKE ?)"
            params.extend([termo, termo, termo, termo])

        query += " ORDER BY id DESC"

        with get_lic_db() as conn:
            rows = conn.execute(query, params).fetchall()

        itens = [avaliar_linha_licenca(dict(r)) for r in rows]
        if status and status != "TODOS":
            itens = [i for i in itens if i["status_efetivo"] == status.lower()]

        projetos_distintos = sorted(
            list({i["projeto"] for i in itens} | set(projetos_padrao))
        )

        resumo = {
            "total": len(itens),
            "ativas": sum(1 for i in itens if i["status_efetivo"] == "ativa"),
            "teste": sum(1 for i in itens if i["status_efetivo"] == "teste"),
            "bloqueadas": sum(1 for i in itens if i["status_efetivo"] == "bloqueada"),
            "vencidas": sum(1 for i in itens if i["status_efetivo"] == "vencida"),
        }

        return itens, projetos_distintos, resumo
    except Exception as e:
        print(f"Aviso listar_licencas: {e}")
        return [], projetos_padrao, resumo_vazio


def criar_licenca(dados: dict) -> dict:
    init_licencas_db()
    projeto = (dados.get("projeto") or "geral").strip().lower().replace(" ", "_")
    cliente_nome = (dados.get("cliente_nome") or "").strip()
    cliente_whatsapp = normalizar_fone(dados.get("cliente_whatsapp") or "")
    plano = (dados.get("plano") or "PRO").strip().upper()
    status = (dados.get("status") or "teste").strip().lower()
    observacoes = (dados.get("observacoes") or "").strip()

    if not cliente_nome:
        raise ValueError("Informe o nome do cliente ou empresa.")

    dias_teste = int(dados.get("dias_teste") or 7)
    exp_str = (dados.get("data_expiracao") or "").strip()[:10]
    if not exp_str:
        exp_str = (hoje_br() + timedelta(days=max(1, dias_teste))).strftime("%Y-%m-%d")

    chave = (dados.get("chave_licenca") or "").strip().upper()
    if not chave:
        chave = gerar_chave_licenca(projeto)

    agora = agora_br_str()

    with get_lic_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO licencas (
                projeto, cliente_nome, cliente_whatsapp, chave_licenca,
                plano, status, data_expiracao, observacoes, criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                projeto,
                cliente_nome,
                cliente_whatsapp,
                chave,
                plano,
                status,
                exp_str,
                observacoes,
                agora,
                agora,
            ),
        )
        novo_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM licencas WHERE id = ?", (novo_id,)).fetchone()

    return avaliar_linha_licenca(dict(row))


def criar_licenca_teste_7dias(projeto: str, cliente_nome: str, cliente_whatsapp: str = "") -> dict:
    nome_limpo = (cliente_nome or "").strip()
    if not nome_limpo:
        raise ValueError("Informe o nome da loja ou empresa para iniciar o teste.")

    data_exp = (hoje_br() + timedelta(days=7)).strftime("%Y-%m-%d")
    return criar_licenca({
        "projeto": projeto or "distribuidora_pdv",
        "cliente_nome": nome_limpo,
        "cliente_whatsapp": cliente_whatsapp,
        "plano": "PRO",
        "status": "teste",
        "dias_teste": 7,
        "data_expiracao": data_exp,
        "observacoes": "Teste grátis de 7 dias iniciado pelo sistema",
    })


def atualizar_licenca(licenca_id: int, dados: dict) -> dict | None:
    init_licencas_db()
    with get_lic_db() as conn:
        atual = conn.execute("SELECT * FROM licencas WHERE id = ?", (licenca_id,)).fetchone()
        if not atual:
            return None

        projeto = (dados.get("projeto") or atual["projeto"]).strip().lower().replace(" ", "_")
        cliente_nome = (dados.get("cliente_nome") or atual["cliente_nome"]).strip()
        cliente_whatsapp = normalizar_fone(
            dados.get("cliente_whatsapp") if "cliente_whatsapp" in dados else atual["cliente_whatsapp"]
        )
        plano = (dados.get("plano") or atual["plano"]).strip().upper()
        status = (dados.get("status") or atual["status"]).strip().lower()
        data_expiracao = (dados.get("data_expiracao") or atual["data_expiracao"]).strip()[:10]
        observacoes = dados.get("observacoes") if "observacoes" in dados else atual["observacoes"]
        agora = agora_br_str()

        conn.execute(
            """
            UPDATE licencas
            SET projeto = ?, cliente_nome = ?, cliente_whatsapp = ?, plano = ?,
                status = ?, data_expiracao = ?, observacoes = ?, atualizado_em = ?
            WHERE id = ?
            """,
            (
                projeto,
                cliente_nome,
                cliente_whatsapp,
                plano,
                status,
                data_expiracao,
                (observacoes or "").strip(),
                agora,
                licenca_id,
            ),
        )
        row = conn.execute("SELECT * FROM licencas WHERE id = ?", (licenca_id,)).fetchone()

    return avaliar_linha_licenca(dict(row))


def renovar_dias_licenca(licenca_id: int, dias: int = 30) -> dict | None:
    init_licencas_db()
    with get_lic_db() as conn:
        atual = conn.execute("SELECT * FROM licencas WHERE id = ?", (licenca_id,)).fetchone()
        if not atual:
            return None

        base_data = hoje_br()
        try:
            exp_atual = datetime.strptime((atual["data_expiracao"] or "")[:10], "%Y-%m-%d").date()
            if exp_atual >= base_data:
                base_data = exp_atual
        except ValueError:
            pass

        nova_exp = (base_data + timedelta(days=int(dias))).strftime("%Y-%m-%d")
        agora = agora_br_str()

        conn.execute(
            """
            UPDATE licencas
            SET data_expiracao = ?, status = 'ativa', atualizado_em = ?
            WHERE id = ?
            """,
            (nova_exp, agora, licenca_id),
        )
        row = conn.execute("SELECT * FROM licencas WHERE id = ?", (licenca_id,)).fetchone()

    return avaliar_linha_licenca(dict(row))


def alternar_bloqueio_licenca(licenca_id: int) -> dict | None:
    init_licencas_db()
    with get_lic_db() as conn:
        atual = conn.execute("SELECT * FROM licencas WHERE id = ?", (licenca_id,)).fetchone()
        if not atual:
            return None

        novo_status = "ativa" if (atual["status"] or "").lower() == "bloqueada" else "bloqueada"
        agora = agora_br_str()

        conn.execute(
            "UPDATE licencas SET status = ?, atualizado_em = ? WHERE id = ?",
            (novo_status, agora, licenca_id),
        )
        row = conn.execute("SELECT * FROM licencas WHERE id = ?", (licenca_id,)).fetchone()

    return avaliar_linha_licenca(dict(row))


def excluir_licenca(licenca_id: int) -> bool:
    init_licencas_db()
    with get_lic_db() as conn:
        cur = conn.execute("DELETE FROM licencas WHERE id = ?", (licenca_id,))
        return cur.rowcount > 0


def registrar_aviso_pagamento_pix(dados: dict) -> dict:
    init_licencas_db()
    chave = (dados.get("chave_licenca") or "").strip().upper()
    if not chave:
        raise ValueError("Chave de licença não informada.")

    projeto = (dados.get("projeto") or "distribuidora_pdv").strip().lower()
    cliente_nome = (dados.get("cliente_nome") or "Cliente PDV").strip()
    cliente_whatsapp = normalizar_fone(dados.get("cliente_whatsapp") or "")
    valor = float(dados.get("valor") or 89.90)
    txid = (dados.get("txid") or "").strip()
    agora = agora_br_str()

    with get_lic_db() as conn:
        existente = conn.execute(
            "SELECT * FROM pagamentos_pendentes WHERE chave_licenca = ? AND status = 'pendente' ORDER BY id DESC LIMIT 1",
            (chave,),
        ).fetchone()
        if existente:
            return dict(existente)

        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO pagamentos_pendentes (
                chave_licenca, projeto, cliente_nome, cliente_whatsapp,
                valor, txid, status, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, 'pendente', ?)
            """,
            (chave, projeto, cliente_nome, cliente_whatsapp, valor, txid, agora),
        )
        novo_id = cursor.lastrowid
        criado = conn.execute("SELECT * FROM pagamentos_pendentes WHERE id = ?", (novo_id,)).fetchone()
        return dict(criado)


def listar_pagamentos_pendentes() -> list[dict]:
    try:
        init_licencas_db()
        with get_lic_db() as conn:
            rows = conn.execute(
                "SELECT * FROM pagamentos_pendentes WHERE status = 'pendente' ORDER BY id DESC"
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"Aviso listar_pagamentos_pendentes: {e}")
        return []


def aprovar_pagamento_pix(pagamento_id: int, dias: int = 30) -> dict | None:
    init_licencas_db()
    with get_lic_db() as conn:
        pag = conn.execute("SELECT * FROM pagamentos_pendentes WHERE id = ?", (pagamento_id,)).fetchone()
        if not pag:
            return None

        chave = pag["chave_licenca"].strip().upper()
        agora = agora_br_str()
        lic = conn.execute("SELECT * FROM licencas WHERE chave_licenca = ?", (chave,)).fetchone()

    if lic:
        renovar_dias_licenca(lic["id"], dias=dias)
    else:
        criar_licenca({
            "projeto": pag["projeto"] or "distribuidora_pdv",
            "cliente_nome": pag["cliente_nome"] or "Cliente PDV",
            "cliente_whatsapp": pag["cliente_whatsapp"] or "",
            "plano": "PRO",
            "status": "ativa",
            "dias_teste": dias,
            "chave_licenca": chave,
            "observacoes": f"Ativada via Pix (R$ {float(pag['valor']):.2f})",
        })

    with get_lic_db() as conn:
        conn.execute(
            "UPDATE pagamentos_pendentes SET status = 'aprovado', resolvido_em = ? WHERE id = ?",
            (agora, pagamento_id),
        )

    return dict(pag)


def rejeitar_pagamento_pix(pagamento_id: int) -> bool:
    init_licencas_db()
    agora = agora_br_str()
    with get_lic_db() as conn:
        cur = conn.execute(
            "UPDATE pagamentos_pendentes SET status = 'rejeitado', resolvido_em = ? WHERE id = ?",
            (agora, pagamento_id),
        )
        return cur.rowcount > 0


def validar_chave_api(chave: str, projeto: str = "") -> dict:
    init_licencas_db()
    chave_limpa = (chave or "").strip().upper()
    projeto_limpo = (projeto or "").strip().lower()

    if not chave_limpa:
        return {
            "valida": False,
            "status": "invalida",
            "motivo": "Chave de licença não informada.",
        }

    with get_lic_db() as conn:
        row = conn.execute(
            "SELECT * FROM licencas WHERE UPPER(chave_licenca) = ?",
            (chave_limpa,),
        ).fetchone()

    if not row:
        return {
            "valida": False,
            "status": "nao_encontrada",
            "motivo": "Chave não encontrada na central PsyNet.",
        }

    info = avaliar_linha_licenca(dict(row))

    if projeto_limpo and info["projeto"].lower() != projeto_limpo:
        return {
            "valida": False,
            "status": "projeto_incompativel",
            "projeto_cadastrado": info["projeto"],
            "motivo": f"Esta chave pertence ao projeto '{info['projeto']}'.",
        }

    return {
        "valida": info["valida"],
        "status": info["status_efetivo"],
        "plano": info["plano"],
        "projeto": info["projeto"],
        "cliente_nome": info["cliente_nome"],
        "data_expiracao": info["data_expiracao"],
        "dias_restantes": info["dias_restantes"],
        "motivo": "Licença ativa." if info["valida"] else f"Licença {info['status_efetivo']}.",
    }
