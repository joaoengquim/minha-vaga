# Minha Vaga

Painel de vagas com nota de compatibilidade, dicas de candidatura e quadro de candidaturas.

```
minhavaga/
├── public/              site (Firebase Hosting)
│   ├── index.html       o app
│   ├── config.js        configuração: modo demo ou Firebase
│   └── demo-data.js     vagas de exemplo (só para a demo)
├── functions/           coleta automática (Python)
│   ├── main.py
│   └── requirements.txt
├── firestore.rules      quem pode ler e gravar
├── firebase.json
└── .firebaserc          ID do projeto
```

## 1. Ver a demo no computador

Abra `public/index.html` no navegador. Com `firebase: null` em `config.js`, o app usa as vagas de `demo-data.js` e guarda o andamento só no navegador.

## 2. Preparar o Firebase (uma vez)

1. Instale o [Node.js](https://nodejs.org) e, no terminal, rode `npm install -g firebase-tools`. Depois, `firebase login`.
2. No [Console do Firebase](https://console.firebase.google.com), crie um projeto (por exemplo, `minha-vaga`).
3. Mude para o plano **Blaze** (pago por uso). Ele é exigido para funções agendadas e para acessar os sites de vagas. Para uma pessoa, o custo tende a ficar perto de zero; vale criar um alerta de orçamento no Google Cloud.
4. Em **Firestore Database**, crie o banco (região `southamerica-east1`, São Paulo).
5. Em **Authentication > Método de login**, ative o **Google**.
6. Em **Configurações do projeto > Seus apps**, adicione um **App da Web** e copie o objeto `firebaseConfig`.

## 3. Ajustar os arquivos

- `public/config.js`: troque `firebase: null` pelo objeto copiado no passo 6.
- `.firebaserc`: troque `ID-DO-SEU-PROJETO` pelo ID do projeto.
- `firestore.rules`: a lista de e-mails que podem entrar no app (hoje: joaoengquim@gmail.com e lizandradias2@hotmail.com). Para incluir alguém, acrescente o e-mail ali.

## 4. Publicar

Na pasta `minhavaga`, rode:

```
firebase deploy
```

O endereço do app aparece no fim (algo como `https://minha-vaga.web.app`).

## Publicação automática pelo GitHub

O arquivo `.github/workflows/deploy.yml` publica site, regras e funções no Firebase toda vez que uma alteração chega à branch `main`. Para ativar (uma vez):

1. No Console do Firebase: **Configurações do projeto > Contas de serviço > Gerar nova chave privada**. Um arquivo `.json` é baixado. Não coloque esse arquivo no repositório.
2. No GitHub: repositório **minha-vaga > Settings > Secrets and variables > Actions > New repository secret**. Nome: `FIREBASE_SERVICE_ACCOUNT`. Valor: todo o conteúdo do arquivo `.json`.
3. Envie qualquer alteração para a `main` (ou abra a aba **Actions > Publicar no Firebase > Run workflow**).

Se a publicação das funções der erro de permissão, dê à conta de serviço, no Google Cloud > IAM, os papéis: Administrador do Firebase, Administrador do Cloud Functions, Usuário da conta de serviço, Administrador do Cloud Scheduler e Administrador do Artifact Registry.

## Como funciona

**Usuários.** Cada pessoa tem uma conta em `contas/{email}` (nome, papel, ativo, acessos e andamento), um perfil em `perfis/{email}` (currículo, cargos, cidade, palavras-chave, certificados, currículo padrão) e as próprias vagas em `contas/{email}/vagas`. O usuário **master** vê a aba **Admin**: lista de usuários, inclusão de novos e-mails, edição de nome, papel e bloqueio, e um painel de cada pessoa (vagas, candidaturas, acessos, perfil e última coleta). Na primeira entrada, as contas iniciais são criadas e os dados antigos migram para a conta da Lizandra.

**Funções.**
- `entrar`: chamada a cada login; confere a conta e registra o acesso.
- `coletar_vagas`: das 6h às 9h30, de meia em meia hora, faz as buscas de todos os perfis com cargos e cidade.
- `analisar_vaga_conta`: analisa cada vaga nova com o Gemini e avisa se a nota for alta.
- `analisar_pendentes`: de hora em hora, analisa vagas que ficaram sem análise.
- `importar_curriculo`: lê o currículo enviado, sugere áreas, cargos e palavras-chave e monta o currículo padrão.
- `registrar_certificado`: lê o certificado de um curso concluído e cria uma nova versão do currículo padrão.
- `gerar_material`: currículo sob medida, carta e preparação para entrevista.
- `lembrar_followup` e `limpar_vagas_antigas`: lembretes diários e limpeza semanal.

## IA: Claude e Gemini

- **Gemini** (Vertex AI do próprio projeto, sem chave) faz a análise das vagas, que é o volume diário.
- **Claude** (API da Anthropic, usando os créditos mensais do plano Team) escreve currículo sob medida, carta e preparação para entrevista, e lê o currículo enviado na aba Perfil. Se o Claude falhar (créditos do mês acabaram, chave ausente, fora do ar), o Gemini assume sozinho.
- A chave do Claude fica no Google Cloud > Segurança > **Secret Manager**, com o nome `ANTHROPIC_API_KEY`. Nunca coloque a chave no código ou no GitHub.
- Modelo do Claude: `CLAUDE_MODELO` em `functions/main.py`.


## Atenção

- LinkedIn e Glassdoor costumam bloquear acessos de servidores na nuvem. Se os registros mostrarem erro 403 ou 429 nesses sites, o Indeed continua funcionando; para os outros, só com um serviço de proxy (parâmetro `proxies` em `buscar()`).
- Os sites de vagas proíbem coleta automática nos termos de uso. Para uso pessoal o risco é baixo; abrir o app para o público é outra conversa.
