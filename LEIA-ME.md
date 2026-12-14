# Bot de currículos personalizados (grátis)

Para cada vaga, o bot gera um currículo de 1 página focado no que a vaga pede, uma carta de apresentação e o
e-mail de candidatura. Ele usa **só** o que está no `perfil.md`: reescreve, reordena e destaca, mas não inventa.
Um segundo modelo de IA confere se algo foi inventado e manda corrigir.

## Primeira vez
1. Preencha o `perfil.md` com TUDO sobre você (quanto mais detalhes, melhor) e apague as palavras PREENCHA.
2. Teste as chaves: `bash curriculo.sh testar`

## Uso
    cd ~/Documents/Codes/automação-dev/curriculos
    bash curriculo.sh                     # pergunta o link da vaga (ou cole o texto e digite FIM)
    bash curriculo.sh https://...         # uma vaga pelo link
    bash curriculo.sh vaga.txt            # uma vaga salva em arquivo
    bash curriculo.sh lote vagas.txt      # várias vagas, um link por linha

Se o site exigir login (comum no LinkedIn), o bot pede para você colar o texto da vaga.

## O que sai, em `saida/<data>_<empresa>_<cargo>/`
- `Curriculo - Seu Nome.pdf`: o currículo para anexar
- `curriculo.txt`: o mesmo em texto, para colar em formulários (Gupy etc.)
- `carta.txt`: carta de apresentação
- `email.txt`: assunto e texto do e-mail de candidatura
- na tela: nota de aderência à vaga, pontos fortes e o que falta

Todas as vagas ficam registradas em `candidaturas.csv` (abre no Excel/LibreOffice). Atualize a coluna `status`
(entrevista, recusado...) para acompanhar.

## Envio automático por e-mail (opcional)
Para vagas que pedem "envie o currículo para rh@empresa.com": configure `EMAIL_REMETENTE` e `EMAIL_SENHA_APP` no `.env`
(senha de app do Gmail, veja o `.env`). O bot mostra o e-mail e **pergunta antes de enviar**.
Em sites (LinkedIn, Gupy...) o envio é com você: os termos desses sites proíbem bots e bloqueiam contas.

## Pelo WhatsApp (Hermes)
Mande para você mesmo no WhatsApp (conversa com o Hermes):

    vaga: https://link-da-vaga

ou `vaga:` seguido do texto da vaga. O Hermes roda o `vaga_whatsapp.sh`, e o bot te devolve o PDF, a nota de aderência
e a carta em 1 a 3 minutos. Se o site pedir login, o bot pede para você mandar o texto.
O aviso usa `hermes send` (sem IA). A skill fica em `~/.hermes/skills/productivity/curriculo-vaga/SKILL.md`.
Nada disso depende do Claude Code: funciona só com o Hermes (modelo NVIDIA) e as chaves grátis do `.env`.
