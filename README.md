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

- A função `coletar_vagas` roda às 6h00, 6h30, 7h00 e 7h30 (horário de Brasília). Cada rodada faz 5 das 20 buscas e grava em `vagas` as que têm nota 10 ou mais.
- A função `limpar_vagas_antigas` apaga, todo domingo, vagas publicadas há mais de 30 dias.
- O andamento (etapa e anotações de cada vaga) fica em `usuarios/{id do usuário}`.
- Para mudar cargos, cidade ou palavras-chave, edite as listas no topo de `functions/main.py` e rode `firebase deploy --only functions`.

Para rodar uma coleta na hora, sem esperar o horário: Google Cloud Console > Cloud Scheduler > `firebase-schedule-coletar_vagas…` > **Forçar execução**. Os registros ficam em Console do Firebase > Functions > Registros.

## Atenção

- LinkedIn e Glassdoor costumam bloquear acessos de servidores na nuvem. Se os registros mostrarem erro 403 ou 429 nesses sites, o Indeed continua funcionando; para os outros, só com um serviço de proxy (parâmetro `proxies` em `buscar()`).
- Os sites de vagas proíbem coleta automática nos termos de uso. Para uso pessoal o risco é baixo; abrir o app para o público é outra conversa.

## Próximo passo: dicas com IA

Hoje as dicas saem de regras no próprio `index.html`. Para dicas escritas por IA, crie em `functions/main.py` uma função disparada quando uma vaga nova entra em `vagas` (`firestore_fn.on_document_created`). Ela manda o currículo e o anúncio para a API escolhida (Claude, GPT ou Gemini) e grava a resposta num campo `dicas` da vaga. Guarde a chave da API com `firebase functions:secrets:set`, nunca no código.
