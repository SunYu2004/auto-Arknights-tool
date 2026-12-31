# Windows only. Query connection ownership without opening sockets.
$ErrorActionPreference='Stop'
function Get-RulerLinkVerdict {
    param($Client,$Peer,$Listener,$ProcessInfo)
    if ($Client.State -ne 'Established') { return '未处于已建立状态' }
    if (-not $Peer) { return '未找到对应服务端，稍后复查' }
    if ($Peer.State -in @('FinWait1','FinWait2','Closing','LastAck','TimeWait')) {
        return '服务端已开始关闭，客户端仍保留旧连接'
    }
    if (-not $Listener) { return '没有本机监听实例，连接可能正在退出' }
    if ($Peer.OwningProcess -ne $Listener.OwningProcess) {
        return '连接属于其他实例，与当前监听者不一致'
    }
    if ($Peer.State -ne 'Established') { return '两端状态不一致，稍后复查' }
    if ($ProcessInfo -and $ProcessInfo.Responding -eq $false) {
        return '连接属于当前实例，但客户端窗口无响应'
    }
    return '对应当前监听实例，仍需查看截图编号是否更新'
}
function Show-RulerTCP {
    $rows=@(Get-NetTCPConnection -ErrorAction Stop | Where-Object {
        ($_.LocalPort -eq 2606 -or $_.RemotePort -eq 2606) -and
        $_.LocalAddress -in @('127.0.0.1','0.0.0.0')
    })
    $listener=$rows | Where-Object State -eq 'Listen' | Select-Object -First 1
    if ($listener) {
        $owner=Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
        Write-Output ("2606 监听者  {0}  PID {1}" -f $owner.ProcessName,$listener.OwningProcess)
    } else { Write-Output '2606 当前没有 IPv4 监听者。' }
    $repl=@(Get-Process -Name 'repl-app' -ErrorAction SilentlyContinue)
    $links=@(foreach ($client in $rows) {
        if ($client.RemotePort -ne 2606 -or $client.RemoteAddress -ne '127.0.0.1' -or $client.OwningProcess -eq 0) { continue }
        $proc=Get-Process -Id $client.OwningProcess -ErrorAction SilentlyContinue
        if (-not $proc) { $proc=$repl | Where-Object Id -eq $client.OwningProcess | Select-Object -First 1 }
        $peer=$rows | Where-Object {
            $_.LocalPort -eq 2606 -and $_.RemotePort -eq $client.LocalPort -and
            $_.LocalAddress -eq $client.RemoteAddress -and $_.RemoteAddress -eq $client.LocalAddress
        } | Select-Object -First 1
        [pscustomobject]@{
            '客户端'=$proc.ProcessName
            '进程号'=$client.OwningProcess
            '本地端口'=$client.LocalPort
            '客户端状态'=$client.State
            '对端进程号'=$peer.OwningProcess
            '服务端状态'=$peer.State
            '判断'=(Get-RulerLinkVerdict $client $peer $listener $proc)
        }
    })
    if ($links.Count) { $links | Format-List } else { Write-Output '未找到本机客户端连接。' }
    Write-Output '只读快照。切换期间请间隔几秒复查。不会关闭程序，不会发送查询。'
}
if ($MyInvocation.InvocationName -ne '.') { Show-RulerTCP }
