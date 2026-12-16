using System.Diagnostics;
using Microsoft.Azure.Functions.Worker;
using Microsoft.DurableTask;
using Microsoft.DurableTask.Client;
using Microsoft.Extensions.Logging;

public sealed class Functions(ILogger<Functions> log)
{
    private const string ControllerId = "aca-ado-pool-controller-v1";

    [Function(nameof(EnsureController))]
    public async Task EnsureController([TimerTrigger("0 * * * * *")] TimerInfo timer,
        [DurableClient] DurableTaskClient client)
    {
        var current = await client.GetInstanceAsync(ControllerId);
        if (current is null || current.RuntimeStatus is OrchestrationRuntimeStatus.Completed
            or OrchestrationRuntimeStatus.Failed or OrchestrationRuntimeStatus.Terminated)
        {
            // Pass input explicitly: with only `options:` named, the 3- and 4-parameter
            // overloads both match (CS0121) in current Microsoft.DurableTask.Client.
            await client.ScheduleNewOrchestrationInstanceAsync(nameof(PoolController),
                input: null, options: new StartOrchestrationOptions { InstanceId = ControllerId });
        }
    }

    [Function(nameof(PoolController))]
    public static async Task PoolController([OrchestrationTrigger] TaskOrchestrationContext ctx)
    {
        var logger = ctx.CreateReplaySafeLogger(nameof(PoolController));
        try
        {
            await ctx.CallActivityAsync<string>(nameof(ReconcilePool), "reconcile");
        }
        catch (TaskFailedException)
        {
            // Activity exception is sanitized. Retry by observing actual state, not by replaying a blind create.
            logger.LogWarning("Pool reconciliation failed; will reconcile actual state again.");
        }
        await ctx.CreateTimer(ctx.CurrentUtcDateTime.AddSeconds(15), CancellationToken.None);
        ctx.ContinueAsNew();
    }

    [Function(nameof(ReconcilePool))]
    public async Task<string> ReconcilePool([ActivityTrigger] string _, CancellationToken cancellation)
    {
        using var p = new Process { StartInfo = new ProcessStartInfo
        {
            FileName = "/opt/venv/bin/python",
            ArgumentList = { "/opt/controller/reconcile.py" },
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false
        }};
        p.Start();
        var stdout = p.StandardOutput.ReadToEndAsync();
        var stderr = p.StandardError.ReadToEndAsync();
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        deadline.CancelAfter(TimeSpan.FromMinutes(6));
        try { await p.WaitForExitAsync(deadline.Token); }
        catch { if (!p.HasExited) p.Kill(entireProcessTree: true); throw; }
        var output = await stdout;
        // Never forward stderr or raw SDK exceptions (could contain credentials).
        await stderr;
        if (p.ExitCode != 0)
        {
            log.LogError("Reconciliation failed: {Status}", output.Trim());
            throw new InvalidOperationException("Pool reconciliation failed. See sanitized controller events.");
        }
        log.LogInformation("Pool reconciliation: {Status}", output.Trim());
        return "ok";
    }
}
