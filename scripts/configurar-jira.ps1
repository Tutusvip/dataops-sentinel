# Salva o e-mail e o token de API do Jira como variaveis de ambiente do seu usuario do Windows.
# O token e digitado numa caixa oculta e nunca aparece na tela, em arquivos ou no chat.
# Uso: clique com o botao direito neste arquivo > "Executar com o PowerShell".

$ErrorActionPreference = "Stop"

function Wait-AnyKey([string]$message) {
    # Le uma tecla sem mostrar nada na tela: nunca aceita texto colado.
    Write-Host $message
    [void][Console]::ReadKey($true)
}
Write-Host ""
Write-Host "=== Configurar acesso do DataOps Sentinel ao Jira ===" -ForegroundColor Cyan
Write-Host ""

$email = Read-Host "Seu e-mail da conta Atlassian (ex.: voce@exemplo.com)"
if (-not $email -or $email -notmatch "@") {
    Write-Host "E-mail invalido. Rode o script de novo." -ForegroundColor Red
    Wait-AnyKey "Pressione qualquer tecla para fechar."
    exit 1
}

$secure = Read-Host "Cole o token de API (Ctrl+V) e pressione Enter. Ele fica oculto" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}

$email = $email.Trim()
$token = ($token -replace '\s', '')
if (-not $token -or $token.Length -lt 20) {
    Write-Host "Token vazio ou curto demais. Copie o token inteiro e rode o script de novo." -ForegroundColor Red
    Wait-AnyKey "Pressione qualquer tecla para fechar."
    exit 1
}
Write-Host ("Token recebido com {0} caracteres (o normal fica perto de 190)." -f $token.Length)
if ($token.Length -gt 260) {
    Write-Host "Parece que o token foi colado duas vezes. Rode o script de novo e cole uma vez so." -ForegroundColor Yellow
    Wait-AnyKey "Pressione qualquer tecla para fechar."
    exit 1
}

Write-Host ""
Write-Host "Testando o acesso em https://sentinaldb.atlassian.net ..." -ForegroundColor Cyan
$pair = "{0}:{1}" -f $email, $token
$basic = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes($pair))
$me = $null
for ($attempt = 1; $attempt -le 5 -and -not $me; $attempt++) {
    try {
        $me = Invoke-RestMethod -Uri "https://sentinaldb.atlassian.net/rest/api/3/myself" -Headers @{ Authorization = "Basic $basic"; Accept = "application/json" }
    } catch {
        $status = $null
        if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode }
        if ($status -eq 401 -and $attempt -lt 5) {
            Write-Host ("Ainda nao autorizado (tentativa {0} de 5). Tokens novos levam ate 1 minuto; tentando de novo em 15 s..." -f $attempt) -ForegroundColor Yellow
            Start-Sleep -Seconds 15
        } else {
            Write-Host "O Jira recusou o acesso. Confira se o e-mail e o da conta do Jira e se o token foi copiado inteiro (uma vez so)." -ForegroundColor Red
            Write-Host ("Detalhe: {0}" -f $_.Exception.Message)
            Wait-AnyKey "Pressione qualquer tecla para fechar."
            exit 1
        }
    }
}
Write-Host ("Conectado como: {0}" -f $me.displayName) -ForegroundColor Green

[Environment]::SetEnvironmentVariable("JIRA_EMAIL", $email, "User")
[Environment]::SetEnvironmentVariable("JIRA_API_TOKEN", $token, "User")
$token = $null
$pair = $null
$basic = $null

Write-Host ""
Write-Host "Pronto! JIRA_EMAIL e JIRA_API_TOKEN foram salvos no seu usuario do Windows." -ForegroundColor Green
Write-Host "Agora feche e reabra o VS Code para o Claude enxergar as variaveis."
Write-Host ""
Wait-AnyKey "Pressione qualquer tecla para fechar."
