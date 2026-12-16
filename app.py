import os
import re
import json
import sqlite3
import smtplib
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import quote
from email.mime.text import MIMEText

import gspread
from oauth2client.service_account import ServiceAccountCredentials
from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

from licencas import (
    init_licencas_db,
    listar_licencas,
    criar_licenca,
    criar_licenca_teste_7dias,
    atualizar_licenca,
    renovar_dias_licenca,
    alternar_bloqueio_licenca,
    excluir_licenca,
    validar_chave_api,
    registrar_aviso_pagamento_pix,
    listar_pagamentos_pendentes,
    aprovar_pagamento_pix,
    rejeitar_pagamento_pix,
    hoje_br,
    gerar_chave_licenca,
    fechar_lic_db_requisicao,
)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
TEMPLATE_DIR = os.path.join(BASE_DIR, "modelos") if os.path.isdir(os.path.join(BASE_DIR, "modelos")) else os.path.join(BASE_DIR, "templates")
STATIC_DIR = os.path.join(BASE_DIR, "estático") if os.path.isdir(os.path.join(BASE_DIR, "estático")) else os.path.join(BASE_DIR, "static")

app = Flask(__name__, template_folder=TEMPLATE_DIR, static_folder=STATIC_DIR)
app.secret_key = os.environ.get("SECRET_KEY", "psynet-chave-secreta-2026")
app.teardown_appcontext(fechar_lic_db_requisicao)

ADMIN_SENHA = os.environ.get("ADMIN_SENHA", "psynet2026")
WHATSAPP_NUMERO = "5527992584747"
PSYNET_CHAVE_PIX = os.environ.get("PSYNET_CHAVE_PIX", "ffb74477-5a53-4016-b6dc-ef66366a74a8")
PSYNET_VALOR_MENSAL = float(os.environ.get("PSYNET_VALOR_MENSAL", "89.90"))
PDV_APP_URL = os.environ.get("PDV_APP_URL", "https://psynet-distribuidora-pdv.onrender.com")

DB_PATH = os.path.join(BASE_DIR, "psynet_portfolio.db")
UPLOAD_FOTOS = os.path.join(STATIC_DIR, "uploads", "fotos")
UPLOAD_VIDEOS = os.path.join(STATIC_DIR, "uploads", "videos")

os.makedirs(UPLOAD_FOTOS, exist_ok=True)
os.makedirs(UPLOAD_VIDEOS, exist_ok=True)

EXTENSOES_FOTO = {"png", "jpg", "jpeg", "webp", "gif"}
EXTENSOES_VIDEO = {"mp4", "webm", "ogg"}

_BANCOS_INICIALIZADOS = False


@app.route("/ping")
def ping():
    return "ok", 200


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=3)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS projetos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL,
                categoria TEXT NOT NULL,
                modelo_negocio TEXT NOT NULL,
                resumo TEXT NOT NULL,
                descricao TEXT NOT NULL,
                valor TEXT,
                link_pagamento TEXT,
                link_demo TEXT,
                video_url TEXT,
                video_arquivo TEXT,
                destaque INTEGER DEFAULT 0,
                criado_em TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS projeto_fotos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                projeto_id INTEGER NOT NULL,
                arquivo TEXT NOT NULL,
                FOREIGN KEY (projeto_id) REFERENCES projetos (id) ON DELETE CASCADE
            )
            """
        )

        total = conn.execute("SELECT COUNT(*) FROM projetos").fetchone()[0]
        if total == 0:
            agora = datetime.now().strftime("%d/%m/%Y")
            conn.execute(
                """
                INSERT INTO projetos (
                    nome, categoria, modelo_negocio, resumo, descricao,
                    valor, link_pagamento, link_demo, video_url, destaque, criado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "PsyNet Distribuidora PDV (Multi-Loja & QR Code)",
                    "Sistemas & SaaS",
                    "Assinatura Mensal + Teste 7 Dias",
                    "PDV rápido com leitor de código de barras, autoatendimento QR Code para clientes, fidelidade WhatsApp e ambiente isolado por loja.",
                    "Sistema web e PWA instalável para distribuidoras de bebidas. Cada loja possui banco isolado e licença própria, com 7 dias de teste grátis ou assinatura mensal via Pix.",
                    "R$ 89,90/mês (7 dias grátis)",
                    "/distribuidora-pdv",
                    "/distribuidora-pdv",
                    "",
                    1,
                    agora,
                ),
            )
            conn.execute(
                """
                INSERT INTO projetos (
                    nome, categoria, modelo_negocio, resumo, descricao,
                    valor, link_pagamento, link_demo, video_url, destaque, criado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "PsyNet ERP V50 (SaaS & Desktop Híbrido)",
                    "Sistemas & SaaS",
                    "Assinatura + Licença",
                    "Sistema completo de gestão comercial e PDV para oficinas e autocenters com IA integrada para cotação de peças e emissão de PDFs.",
                    "Desenvolvido com arquitetura híbrida (Desktop de alta performance + Nuvem), o PsyNet ERP V50 oferece controle de Ordens de Serviço, estoque, financeiro blindado, CRM de clientes, assistente de preços com Inteligência Artificial (Gemini), disparo direto no WhatsApp e módulo fiscal NF-e.",
                    "A partir de R$ 89,90/mês",
                    "",
                    "/erp",
                    "https://www.youtube.com/watch?v=7YzXQvQloaI",
                    0,
                    agora,
                ),
            )


def garantir_bancos_inicializados():
    global _BANCOS_INICIALIZADOS
    if _BANCOS_INICIALIZADOS:
        return
    try:
        init_db()
    except Exception as e:
        print(f"Aviso ao inicializar SQLite: {e}")

    try:
        init_licencas_db()
        _BANCOS_INICIALIZADOS = True
    except Exception as e:
        print(f"Aviso ao inicializar banco de licenças: {e}")


def arquivo_permitido(filename, extensoes):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in extensoes


def extrair_youtube_embed(url):
    if not url:
        return None
    padrao = r"(?:youtube\.com\/(?:watch\?v=|embed\/|shorts\/)|youtu\.be\/)([A-Za-z0-9_-]{11})"
    match = re.search(padrao, url)
    if match:
        return f"https://www.youtube.com/embed/{match.group(1)}"
    return None


def login_obrigatorio(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("admin_logado"):
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)

    return decorated


def carregar_projetos():
    try:
        init_db()
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM projetos ORDER BY destaque DESC, id DESC"
            ).fetchall()

            projetos = []
            for row in rows:
                p = dict(row)
                fotos = conn.execute(
                    "SELECT id, arquivo FROM projeto_fotos WHERE projeto_id = ? ORDER BY id ASC",
                    (p["id"],),
                ).fetchall()
                p["fotos_detalhes"] = [dict(f) for f in fotos]
                p["fotos"] = [f["arquivo"] for f in fotos]
                p["capa"] = p["fotos"][0] if p["fotos"] else None
                p["youtube_embed"] = extrair_youtube_embed(p["video_url"])

                msg_whats = quote(
                    f"Olá Bruno! Vi o projeto *{p['nome']}* no seu portfólio (psynet.net.br) e gostaria de conversar sobre negócios/contratação."
                )
                p["whatsapp_url"] = f"https://wa.me/{WHATSAPP_NUMERO}?text={msg_whats}"
                projetos.append(p)
            return projetos
    except Exception as e:
        print(f"Aviso ao carregar projetos: {e}")
        return []


def enviar_alerta_lead(nome, whatsapp):
    EMAIL_ORIGEM = os.environ.get("EMAIL_USER")
    SENHA_APP = os.environ.get("EMAIL_PASS")

    if not EMAIL_ORIGEM or not SENHA_APP:
        return

    msg = MIMEText(f"Novo Lead no Site PsyNet!\n\nNome: {nome}\nWhatsApp: {whatsapp}")
    msg["Subject"] = f"🚀 Novo Lead: {nome}"
    msg["From"] = EMAIL_ORIGEM
    msg["To"] = EMAIL_ORIGEM

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=10) as server:
            server.login(EMAIL_ORIGEM, SENHA_APP)
            server.send_message(msg)
    except Exception as e:
        print(f"Erro ao enviar e-mail: {e}")


def conectar_planilha():
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    chave_secreta_servidor = os.environ.get("GOOGLE_CREDENTIALS")

    if chave_secreta_servidor:
        credenciais_dict = json.loads(chave_secreta_servidor)
        creds = ServiceAccountCredentials.from_json_keyfile_dict(credenciais_dict, scope)
    else:
        creds = ServiceAccountCredentials.from_json_keyfile_name("credenciais.json", scope)

    client = gspread.authorize(creds)
    return client.open_by_key("1chg_cheVeBLPS-7mfsXol77IZ2EfIXTk3nZlg8qpAkk")


# --- ROTAS PÚBLICAS ---
@app.route("/")
def index():
    projetos = carregar_projetos()
    destaque = next(
        (p for p in projetos if p["destaque"] == 1),
        projetos[0] if projetos else None,
    )
    return render_template("index.html", projetos=projetos, destaque=destaque)


@app.route("/distribuidora-pdv")
def landing_distribuidora_pdv():
    return render_template(
        "landing_pdv.html",
        pdv_url=PDV_APP_URL,
        chave_pix=PSYNET_CHAVE_PIX,
        valor_mensal=PSYNET_VALOR_MENSAL,
        whatsapp_suporte=WHATSAPP_NUMERO,
    )


@app.route("/erp")
def erp():
    return render_template("erp.html")


@app.route("/teste-gratis")
def teste_gratis():
    return render_template("teste_gratis.html")


@app.route("/politica-privacidade-rolador-rpg")
def politica_privacidade_rolador_rpg():
    return render_template("politica_privacidade_rolador_rpg.html")


@app.route("/termos-servico-rolador-rpg")
def termos_servico_rolador_rpg():
    return render_template("termos_servico_rolador_rpg.html")


@app.route("/app-ads.txt")
def app_ads_txt():
    return send_from_directory(STATIC_DIR, "app-ads.txt", mimetype="text/plain; charset=utf-8")


@app.route("/manifest-licencas.json")
def manifest_licencas():
    return jsonify({
        "name": "PsyNet Licenças",
        "short_name": "PsyLicenças",
        "start_url": "/admin/licencas",
        "display": "standalone",
        "background_color": "#0a0a0c",
        "theme_color": "#00b4d8",
        "icons": [
            {
                "src": url_for("static", filename="img/logo.png"),
                "sizes": "192x192",
                "type": "image/png",
            }
        ],
    })


@app.route("/api/licenca/validar", methods=["POST"])
def api_validar_licenca():
    garantir_bancos_inicializados()
    dados = request.get_json(silent=True) or {}
    try:
        resultado = validar_chave_api(
            chave=dados.get("chave", ""),
            projeto=dados.get("projeto", ""),
        )
        return jsonify(resultado)
    except Exception as e:
        return jsonify({"valida": False, "motivo": f"Erro ao consultar licença: {str(e)}"}), 500


@app.route("/api/licenca/teste-gratis", methods=["POST"])
def api_licenca_teste_gratis():
    garantir_bancos_inicializados()
    dados = request.get_json(silent=True) or {}
    try:
        criada = criar_licenca_teste_7dias(
            projeto=dados.get("projeto", "distribuidora_pdv"),
            cliente_nome=dados.get("cliente_nome", ""),
            cliente_whatsapp=dados.get("cliente_whatsapp", ""),
        )
        return jsonify({
            "ok": True,
            "chave_licenca": criada["chave_licenca"],
            "status": criada["status_efetivo"],
            "data_expiracao": criada["data_expiracao"],
            "dias_restantes": criada["dias_restantes"],
        }), 201
    except ValueError as e:
        return jsonify({"erro": str(e)}), 400
    except Exception as e:
        return jsonify({"erro": f"Erro ao gerar teste grátis: {str(e)}"}), 500


@app.route("/api/licenca/assinar-pix", methods=["POST"])
def api_licenca_assinar_pix():
    garantir_bancos_inicializados()
    dados = request.get_json(silent=True) or {}
    nome_loja = (dados.get("cliente_nome") or "").strip()
    whatsapp = (dados.get("cliente_whatsapp") or "").strip()
    if not nome_loja:
        return jsonify({"erro": "Informe o nome da distribuidora."}), 400

    try:
        chave = gerar_chave_licenca("distribuidora_pdv")
        ontem = (hoje_br() - timedelta(days=1)).strftime("%Y-%m-%d")

        criada = criar_licenca({
            "projeto": "distribuidora_pdv",
            "cliente_nome": nome_loja,
            "cliente_whatsapp": whatsapp,
            "plano": "PRO",
            "status": "bloqueada",
            "data_expiracao": ontem,
            "chave_licenca": chave,
            "observacoes": "Aguardando confirmação do Pix (30 dias) pelo site",
        })

        aviso = registrar_aviso_pagamento_pix({
            "chave_licenca": chave,
            "projeto": "distribuidora_pdv",
            "cliente_nome": nome_loja,
            "cliente_whatsapp": whatsapp,
            "valor": PSYNET_VALOR_MENSAL,
            "txid": chave.replace("-", "")[:25],
        })

        return jsonify({
            "ok": True,
            "chave_licenca": criada["chave_licenca"],
            "txid": aviso["txid"],
            "valor": PSYNET_VALOR_MENSAL,
        }), 201
    except Exception as e:
        return jsonify({"erro": f"Erro ao gerar assinatura Pix: {str(e)}"}), 500


@app.route("/api/licenca/avisar-pagamento", methods=["POST"])
def api_licenca_avisar_pagamento():
    garantir_bancos_inicializados()
    dados = request.get_json(silent=True) or {}
    try:
        aviso = registrar_aviso_pagamento_pix(dados)
        return jsonify({"ok": True, "aviso": aviso}), 201
    except ValueError as e:
        return jsonify({"erro": str(e)}), 400
    except Exception as e:
        return jsonify({"erro": f"Erro ao registrar aviso: {str(e)}"}), 500


@app.route("/liberar_download", methods=["POST"])
def liberar_download():
    nome = request.form.get("nome")
    whatsapp = request.form.get("whatsapp")

    try:
        planilha_mestra = conectar_planilha()
        aba_leads = planilha_mestra.get_worksheet(1)
        data_atual = datetime.now().strftime("%d/%m/%Y")

        linha_nova = [nome, whatsapp, data_atual]
        aba_leads.append_row(linha_nova)
        enviar_alerta_lead(nome, whatsapp)

        return render_template("download_liberado.html", nome=nome)
    except Exception as e:
        print(f"Erro ao processar lead: {e}")
        return render_template("download_liberado.html", nome=nome)


# --- ROTAS ADMINISTRATIVAS ---
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        senha = request.form.get("senha", "")
        if senha == ADMIN_SENHA:
            session["admin_logado"] = True
            return redirect(url_for("admin_painel"))
        flash("Senha incorreta.", "erro")
    return render_template("admin.html", modo="login")


@app.route("/admin/logout")
def admin_logout():
    session.pop("admin_logado", None)
    return redirect(url_for("index"))


@app.route("/admin/licencas")
@login_obrigatorio
def admin_licencas_pwa():
    projetos = []
    try:
        garantir_bancos_inicializados()
        _, projetos, _ = listar_licencas()
    except Exception as e:
        print(f"Aviso ao carregar licenças no /admin/licencas: {e}")
        flash("Banco de licenças indisponível no momento.", "erro")
    return render_template("licencas_pwa.html", projetos=projetos)


@app.route("/api/admin/pagamentos-pendentes")
@login_obrigatorio
def api_admin_pagamentos_pendentes():
    try:
        garantir_bancos_inicializados()
        return jsonify({"itens": listar_pagamentos_pendentes()})
    except Exception as e:
        return jsonify({"itens": [], "erro": str(e)}), 500


@app.route("/api/admin/pagamentos-pendentes/<int:pag_id>/aprovar", methods=["POST"])
@login_obrigatorio
def api_admin_aprovar_pagamento(pag_id):
    garantir_bancos_inicializados()
    dados = request.get_json(silent=True) or {}
    dias = int(dados.get("dias") or 30)
    res = aprovar_pagamento_pix(pag_id, dias=dias)
    if not res:
        return jsonify({"erro": "Solicitação não encontrada."}), 404
    return jsonify({"ok": True})


@app.route("/api/admin/pagamentos-pendentes/<int:pag_id>/rejeitar", methods=["POST"])
@login_obrigatorio
def api_admin_rejeitar_pagamento(pag_id):
    garantir_bancos_inicializados()
    ok = rejeitar_pagamento_pix(pag_id)
    if not ok:
        return jsonify({"erro": "Solicitação não encontrada."}), 404
    return jsonify({"ok": True})


@app.route("/api/admin/licencas", methods=["GET", "POST"])
@login_obrigatorio
def api_admin_licencas():
    garantir_bancos_inicializados()
    if request.method == "GET":
        try:
            itens, projetos, resumo = listar_licencas(
                projeto=request.args.get("projeto", "TODOS"),
                status=request.args.get("status", "TODOS"),
                busca=request.args.get("busca", ""),
            )
            return jsonify({"itens": itens, "projetos": projetos, "resumo": resumo})
        except Exception as e:
            return jsonify({"itens": [], "projetos": [], "resumo": {}, "erro": str(e)}), 500

    try:
        dados = request.get_json(silent=True) or {}
        criada = criar_licenca(dados)
        return jsonify(criada), 201
    except ValueError as e:
        return jsonify({"erro": str(e)}), 400
    except Exception as e:
        return jsonify({"erro": f"Erro ao criar licença: {str(e)}"}), 400


@app.route("/api/admin/licencas/<int:licenca_id>", methods=["PUT", "DELETE"])
@login_obrigatorio
def api_admin_licenca_item(licenca_id):
    garantir_bancos_inicializados()
    if request.method == "DELETE":
        ok = excluir_licenca(licenca_id)
        if not ok:
            return jsonify({"erro": "Licença não encontrada."}), 404
        return jsonify({"ok": True})

    dados = request.get_json(silent=True) or {}
    atualizada = atualizar_licenca(licenca_id, dados)
    if not atualizada:
        return jsonify({"erro": "Licença não encontrada."}), 404
    return jsonify(atualizada)


@app.route("/api/admin/licencas/<int:licenca_id>/renovar", methods=["POST"])
@login_obrigatorio
def api_admin_renovar_licenca(licenca_id):
    garantir_bancos_inicializados()
    dados = request.get_json(silent=True) or {}
    dias = int(dados.get("dias") or 30)
    atualizada = renovar_dias_licenca(licenca_id, dias=dias)
    if not atualizada:
        return jsonify({"erro": "Licença não encontrada."}), 404
    return jsonify(atualizada)


@app.route("/api/admin/licencas/<int:licenca_id>/toggle-bloqueio", methods=["POST"])
@login_obrigatorio
def api_admin_toggle_bloqueio(licenca_id):
    garantir_bancos_inicializados()
    atualizada = alternar_bloqueio_licenca(licenca_id)
    if not atualizada:
        return jsonify({"erro": "Licença não encontrada."}), 404
    return jsonify(atualizada)


@app.route("/admin", methods=["GET", "POST"])
@login_obrigatorio
def admin_painel():
    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        categoria = request.form.get("categoria", "Sistemas & SaaS").strip()
        modelo_negocio = request.form.get("modelo_negocio", "Projeto Sob Encomenda").strip()
        resumo = request.form.get("resumo", "").strip()
        descricao = request.form.get("descricao", "").strip()
        valor = request.form.get("valor", "").strip()
        link_pagamento = request.form.get("link_pagamento", "").strip()
        link_demo = request.form.get("link_demo", "").strip()
        video_url = request.form.get("video_url", "").strip()
        destaque = 1 if request.form.get("destaque") == "on" else 0

        if not nome or not resumo or not descricao:
            flash("Preencha o nome, o resumo e a explicação do projeto.", "erro")
            return redirect(url_for("admin_painel"))

        video_arquivo = None
        arquivo_vid = request.files.get("video_arquivo")
        if arquivo_vid and arquivo_vid.filename:
            if arquivo_permitido(arquivo_vid.filename, EXTENSOES_VIDEO):
                nome_seguro = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{secure_filename(arquivo_vid.filename)}"
                arquivo_vid.save(os.path.join(UPLOAD_VIDEOS, nome_seguro))
                video_arquivo = f"uploads/videos/{nome_seguro}"
            else:
                flash("Formato de vídeo inválido. Use MP4, WebM ou OGG.", "erro")
                return redirect(url_for("admin_painel"))

        init_db()
        with get_db() as conn:
            if destaque == 1:
                conn.execute("UPDATE projetos SET destaque = 0")

            cursor = conn.execute(
                """
                INSERT INTO projetos (
                    nome, categoria, modelo_negocio, resumo, descricao,
                    valor, link_pagamento, link_demo, video_url, video_arquivo,
                    destaque, criado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    nome,
                    categoria,
                    modelo_negocio,
                    resumo,
                    descricao,
                    valor,
                    link_pagamento,
                    link_demo,
                    video_url,
                    video_arquivo,
                    destaque,
                    datetime.now().strftime("%d/%m/%Y"),
                ),
            )
            projeto_id = cursor.lastrowid

            fotos = request.files.getlist("fotos")
            for idx, foto in enumerate(fotos):
                if foto and foto.filename and arquivo_permitido(foto.filename, EXTENSOES_FOTO):
                    nome_foto = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{idx}_{secure_filename(foto.filename)}"
                    foto.save(os.path.join(UPLOAD_FOTOS, nome_foto))
                    conn.execute(
                        "INSERT INTO projeto_fotos (projeto_id, arquivo) VALUES (?, ?)",
                        (projeto_id, f"uploads/fotos/{nome_foto}"),
                    )

        flash("Projeto publicado com sucesso!", "sucesso")
        return redirect(url_for("admin_painel"))

    projetos = carregar_projetos()
    return render_template("admin.html", modo="painel", projetos=projetos, projeto_edit=None)


@app.route("/admin/editar/<int:projeto_id>", methods=["GET", "POST"])
@login_obrigatorio
def admin_editar(projeto_id):
    projetos = carregar_projetos()
    projeto_edit = next((p for p in projetos if p["id"] == projeto_id), None)
    if not projeto_edit:
        flash("Projeto não encontrado.", "erro")
        return redirect(url_for("admin_painel"))

    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        categoria = request.form.get("categoria", "Sistemas & SaaS").strip()
        modelo_negocio = request.form.get("modelo_negocio", "Projeto Sob Encomenda").strip()
        resumo = request.form.get("resumo", "").strip()
        descricao = request.form.get("descricao", "").strip()
        valor = request.form.get("valor", "").strip()
        link_pagamento = request.form.get("link_pagamento", "").strip()
        link_demo = request.form.get("link_demo", "").strip()
        video_url = request.form.get("video_url", "").strip()
        destaque = 1 if request.form.get("destaque") == "on" else 0
        remover_video = request.form.get("remover_video") == "on"

        if not nome or not resumo or not descricao:
            flash("Preencha o nome, o resumo e a explicação do projeto.", "erro")
            return redirect(url_for("admin_editar", projeto_id=projeto_id))

        video_arquivo = projeto_edit["video_arquivo"]
        if remover_video and video_arquivo:
            caminho_antigo = os.path.join(STATIC_DIR, video_arquivo)
            if os.path.exists(caminho_antigo):
                os.remove(caminho_antigo)
            video_arquivo = None

        arquivo_vid = request.files.get("video_arquivo")
        if arquivo_vid and arquivo_vid.filename:
            if arquivo_permitido(arquivo_vid.filename, EXTENSOES_VIDEO):
                if video_arquivo:
                    caminho_antigo = os.path.join(STATIC_DIR, video_arquivo)
                    if os.path.exists(caminho_antigo):
                        os.remove(caminho_antigo)
                nome_seguro = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{secure_filename(arquivo_vid.filename)}"
                arquivo_vid.save(os.path.join(UPLOAD_VIDEOS, nome_seguro))
                video_arquivo = f"uploads/videos/{nome_seguro}"
            else:
                flash("Formato de vídeo inválido. Use MP4, WebM ou OGG.", "erro")
                return redirect(url_for("admin_editar", projeto_id=projeto_id))

        init_db()
        with get_db() as conn:
            if destaque == 1:
                conn.execute("UPDATE projetos SET destaque = 0")

            conn.execute(
                """
                UPDATE projetos SET
                    nome = ?, categoria = ?, modelo_negocio = ?, resumo = ?,
                    descricao = ?, valor = ?, link_pagamento = ?, link_demo = ?,
                    video_url = ?, video_arquivo = ?, destaque = ?
                WHERE id = ?
                """,
                (
                    nome,
                    categoria,
                    modelo_negocio,
                    resumo,
                    descricao,
                    valor,
                    link_pagamento,
                    link_demo,
                    video_url,
                    video_arquivo,
                    destaque,
                    projeto_id,
                ),
            )

            fotos = request.files.getlist("fotos")
            for idx, foto in enumerate(fotos):
                if foto and foto.filename and arquivo_permitido(foto.filename, EXTENSOES_FOTO):
                    nome_foto = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{idx}_{secure_filename(foto.filename)}"
                    foto.save(os.path.join(UPLOAD_FOTOS, nome_foto))
                    conn.execute(
                        "INSERT INTO projeto_fotos (projeto_id, arquivo) VALUES (?, ?)",
                        (projeto_id, f"uploads/fotos/{nome_foto}"),
                    )

        flash("Projeto atualizado com sucesso!", "sucesso")
        return redirect(url_for("admin_painel"))

    return render_template("admin.html", modo="painel", projetos=projetos, projeto_edit=projeto_edit)


@app.route("/admin/foto/excluir/<int:foto_id>", methods=["POST"])
@login_obrigatorio
def admin_excluir_foto(foto_id):
    projeto_id = request.form.get("projeto_id")
    init_db()
    with get_db() as conn:
        foto = conn.execute(
            "SELECT arquivo FROM projeto_fotos WHERE id = ?", (foto_id,)
        ).fetchone()
        if foto:
            caminho = os.path.join(STATIC_DIR, foto["arquivo"])
            if os.path.exists(caminho):
                os.remove(caminho)
            conn.execute("DELETE FROM projeto_fotos WHERE id = ?", (foto_id,))
    flash("Foto removida.", "sucesso")
    if projeto_id:
        return redirect(url_for("admin_editar", projeto_id=projeto_id))
    return redirect(url_for("admin_painel"))


@app.route("/admin/destaque/<int:projeto_id>", methods=["POST"])
@login_obrigatorio
def admin_destaque(projeto_id):
    init_db()
    with get_db() as conn:
        conn.execute("UPDATE projetos SET destaque = 0")
        conn.execute("UPDATE projetos SET destaque = 1 WHERE id = ?", (projeto_id,))
    flash("Projeto principal atualizado.", "sucesso")
    return redirect(url_for("admin_painel"))


@app.route("/admin/excluir/<int:projeto_id>", methods=["POST"])
@login_obrigatorio
def admin_excluir(projeto_id):
    init_db()
    with get_db() as conn:
        fotos = conn.execute(
            "SELECT arquivo FROM projeto_fotos WHERE projeto_id = ?", (projeto_id,)
        ).fetchall()
        proj = conn.execute(
            "SELECT video_arquivo FROM projetos WHERE id = ?", (projeto_id,)
        ).fetchone()

        for f in fotos:
            caminho = os.path.join(STATIC_DIR, f["arquivo"])
            if os.path.exists(caminho):
                os.remove(caminho)

        if proj and proj["video_arquivo"]:
            caminho_vid = os.path.join(STATIC_DIR, proj["video_arquivo"])
            if os.path.exists(caminho_vid):
                os.remove(caminho_vid)

        conn.execute("DELETE FROM projeto_fotos WHERE projeto_id = ?", (projeto_id,))
        conn.execute("DELETE FROM projetos WHERE id = ?", (projeto_id,))

    flash("Projeto removido.", "sucesso")
    return redirect(url_for("admin_painel"))


if __name__ == "__main__":
    garantir_bancos_inicializados()
    app.run(debug=True)
