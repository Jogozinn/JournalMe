#region Using declarations
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using NinjaTrader.Cbi;
using NinjaTrader.Gui;
using NinjaTrader.NinjaScript;
#endregion

// JournalMe read-only NinjaTrader desktop bridge.
// Data flow is one-way: NinjaTrader -> JournalMe. This AddOn contains no code
// that submits, changes, cancels, or flattens orders.
namespace NinjaTrader.NinjaScript.AddOns
{
    public class JournalMeBridge : AddOnBase
    {
        private const string BridgeVersion = "0.9.1";
        private readonly HashSet<Account> subscribedAccounts = new HashSet<Account>();
        private readonly object subscriptionsLock = new object();
        private readonly Dictionary<Account, string> sourceNamespaces = new Dictionary<Account, string>();
        private readonly object queueLock = new object();
        private readonly object snapshotLock = new object();
        private readonly HashSet<string> approvedSources = new HashSet<string>(StringComparer.Ordinal);
        private readonly HashSet<string> initializedSources = new HashSet<string>(StringComparer.Ordinal);
        private readonly Dictionary<string, PendingReplayBatch> pendingReplayBatches = new Dictionary<string, PendingReplayBatch>();
        private string lastFailureCode;
        private DateTime lastFailureUtc = DateTime.MinValue;
        private DateTime lastAttemptUtc = DateTime.MinValue;
        private readonly Dictionary<Account, DateTime> lastSnapshotSentUtc = new Dictionary<Account, DateTime>();
        private readonly Dictionary<Account, string> lastSnapshotFingerprint = new Dictionary<Account, string>();
        private Timer heartbeatTimer;
        private int queueFlushRunning;
        private int heartbeatRunning;
        private bool started;
        private BridgeConfig config;

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name = "JournalMeBridge";
                Description = "Read-only JournalMe live execution bridge";
            }
            else if (State == State.Terminated)
            {
                StopBridge();
            }
        }

        protected override void OnWindowCreated(Window window)
        {
            if (!(window is ControlCenter) || started)
                return;

            config = BridgeConfig.Load();
            if (!config.IsConfigured)
            {
                Write("CONFIG_REQUIRED|Create " + BridgeConfig.ConfigPath + " from JournalMe Settings > Broker connections");
                return;
            }

            started = true;
            LoadPendingReplayBatches();
            Account.AccountStatusUpdate += OnAccountStatusUpdate;
            SubscribeExistingAccounts();
            heartbeatTimer = new Timer(_ => Task.Run(() => Heartbeat()), null, TimeSpan.Zero, TimeSpan.FromSeconds(60));
            Write("READY|version=" + BridgeVersion + "|readOnly=true");
        }

        protected override void OnWindowDestroyed(Window window)
        {
            if (window is ControlCenter)
                StopBridge();
        }

        private void SubscribeExistingAccounts()
        {
            List<Account> snapshot;
            lock (Account.All)
                snapshot = Account.All.ToList();
            foreach (Account account in snapshot)
                SubscribeAccount(account);
        }

        private void SubscribeAccount(Account account)
        {
            if (account == null)
                return;
            if (!string.IsNullOrWhiteSpace(config.AccountName) &&
                !string.Equals(account.Name, config.AccountName, StringComparison.OrdinalIgnoreCase))
                return;
            lock (subscriptionsLock)
            {
                if (subscribedAccounts.Contains(account))
                    return;
                account.ExecutionUpdate += OnExecutionUpdate;
                account.AccountItemUpdate += OnAccountItemUpdate;
                subscribedAccounts.Add(account);
            }
        }

        private void ReplayCurrentSession(Account account)
        {
            string sourceNamespace = SourceNamespace(account);
            if (sourceNamespace == null || !IsApproved(account, sourceNamespace) || !IsBrokerConnected(account))
                return;
            // The documented collection contains only current-session executions.
            try
            {
                Execution[] executions;
                lock (account.Executions)
                    executions = account.Executions.ToArray();

                string sourceKey = config.InstallationId + "|" + sourceNamespace + "|" + account.Name;
                PendingReplayBatch batch;
                lock (queueLock)
                {
                    if (!pendingReplayBatches.TryGetValue(sourceKey, out batch))
                    {
                        string batchId = Guid.NewGuid().ToString("D");
                        string[] expectedIds = executions
                            .Where(execution => execution != null && NormalizeSide(execution) != null)
                            .Select(ExternalExecutionId)
                            .Distinct(StringComparer.Ordinal)
                            .ToArray();
                        batch = new PendingReplayBatch(batchId,
                            ExecutionBatchJson(sourceNamespace, account.Name, batchId, expectedIds), expectedIds);
                        SaveReplayBatch(sourceKey, batch);
                        pendingReplayBatches[sourceKey] = batch;
                    }
                }
                bool retryable;
                string error;
                if (!PostJson("/broker-bridge/execution-batches/start", batch.Json, out retryable, out error))
                {
                    lock (subscriptionsLock)
                        initializedSources.Remove(sourceKey);
                    RecordFailure(error);
                    Write("SESSION_REPLAY_HELD|batch_start=" + error);
                    return;
                }
                foreach (Execution execution in executions)
                    if (execution != null)
                        ProcessExecution(execution, execution.Quantity, execution.Price);
                FlushQueue();
            }
            catch (Exception ex) { Write("SESSION_REPLAY_ERROR|" + ex.GetType().Name); }
        }

        private void OnAccountStatusUpdate(object sender, AccountStatusEventArgs e)
        {
            if (e == null || e.Account == null)
                return;
            SubscribeAccount(e.Account);
            string sourceNamespace = SourceNamespace(e.Account);
            if (sourceNamespace != null)
                lock (subscriptionsLock)
                    initializedSources.Remove(SourceKey(e.Account, sourceNamespace));
        }

        private void OnExecutionUpdate(object sender, ExecutionEventArgs e)
        {
            if (e == null || e.Execution == null || e.Execution.Account == null)
                return;
            ProcessExecution(e.Execution, e.Quantity, e.Price);
        }

        private void ProcessExecution(Execution execution, double quantity, double price)
        {
            if (execution == null || execution.Account == null ||
                (!string.IsNullOrWhiteSpace(config.AccountName) &&
                 !string.Equals(execution.Account.Name, config.AccountName, StringComparison.OrdinalIgnoreCase)))
                return;
            string sourceNamespace = SourceNamespace(execution.Account);
            if (sourceNamespace == null || !IsApproved(execution.Account, sourceNamespace))
                return;
            string side = NormalizeSide(execution);
            if (side == null)
            {
                Write("SKIP|unsupported_execution_side");
                return;
            }

            string executionId = ExternalExecutionId(execution);

            decimal commission = Convert.ToDecimal(execution.Commission, CultureInfo.InvariantCulture);
            double pointValue = 0;
            try
            {
                if (execution.Instrument != null && execution.Instrument.MasterInstrument != null)
                    pointValue = execution.Instrument.MasterInstrument.PointValue;
            }
            catch { }

            string json = "{" +
                JsonPair("source_namespace", sourceNamespace) + "," +
                JsonPair("source_account_name", execution.Account.Name) + "," +
                JsonPair("external_execution_id", executionId) + "," +
                JsonPair("external_order_id", execution.OrderId) + "," +
                JsonPair("symbol", execution.Instrument != null ? execution.Instrument.FullName : "unknown") + "," +
                JsonPair("side", side) + "," +
                JsonNumber("quantity", Convert.ToDecimal(quantity, CultureInfo.InvariantCulture)) + "," +
                JsonNumber("price", Convert.ToDecimal(price, CultureInfo.InvariantCulture)) + "," +
                (commission > 0 ? JsonNumber("commission", commission) : "\"commission\":null") + "," +
                (pointValue > 0 ? JsonNumber("point_value", Convert.ToDecimal(pointValue, CultureInfo.InvariantCulture)) : "\"point_value\":null") + "," +
                JsonPair("currency", "USD") + "," +
                JsonPair("executed_at", execution.Time.ToUniversalTime().ToString("O", CultureInfo.InvariantCulture)) + "," +
                "\"source_payload\":{" +
                    JsonPair("bridge_version", BridgeVersion) + "," +
                    JsonPair("ninjatrader_account", execution.Account.Name) + "," +
                    JsonPair("market_position", execution.MarketPosition.ToString()) +
                "}" +
            "}";

            // Persist before attempting delivery so a crash or network outage cannot lose a fill.
            QueueExecution(json, config.InstallationId + "|" + sourceNamespace + "|" + execution.Account.Name);
            Task.Run(() => FlushQueue());
        }

        private void OnAccountItemUpdate(object sender, AccountItemEventArgs e)
        {
            if (e == null || e.Account == null)
                return;
            if (!string.IsNullOrWhiteSpace(config.AccountName) &&
                !string.Equals(e.Account.Name, config.AccountName, StringComparison.OrdinalIgnoreCase))
                return;
            if (e.AccountItem != AccountItem.CashValue
                && e.AccountItem != AccountItem.NetLiquidation
                && e.AccountItem != AccountItem.RealizedProfitLoss
                && e.AccountItem != AccountItem.UnrealizedProfitLoss)
                return;

            Account account = e.Account;
            Task.Run(() => SendAccountSnapshot(account, false));
        }

        private string SourceNamespace(Account account)
        {
            string current = account.Connection != null && account.Connection.Options != null
                ? account.Connection.Options.Name : null;
            lock (subscriptionsLock)
            {
                if (!string.IsNullOrWhiteSpace(current))
                    sourceNamespaces[account] = current;
                string known;
                return sourceNamespaces.TryGetValue(account, out known) ? known : null;
            }
        }

        private string SourceKey(Account account, string sourceNamespace)
        {
            return config.InstallationId + "|" + sourceNamespace + "|" + account.Name;
        }

        private bool IsApproved(Account account, string sourceNamespace)
        {
            lock (subscriptionsLock)
                return approvedSources.Contains(SourceKey(account, sourceNamespace));
        }

        private static bool IsBrokerConnected(Account account)
        {
            return account.Connection != null && account.Connection.Status == ConnectionStatus.Connected;
        }

        private void RecordFailure(string error)
        {
            lock (queueLock)
            {
                lastFailureCode = error;
                lastFailureUtc = DateTime.UtcNow;
            }
        }

        private void DiscoverAccount(Account account)
        {
            string sourceNamespace = SourceNamespace(account);
            if (sourceNamespace == null)
                return;
            bool retryable;
            string error, response;
            string json = "{" + JsonPair("source_namespace", sourceNamespace) + "," +
                JsonPair("source_account_name", account.Name) + "}";
            bool received = PostJson("/broker-bridge/discovered-accounts", json, out retryable, out error, out response);
            string sourceKey = SourceKey(account, sourceNamespace);
            bool approved = received && Regex.IsMatch(response, "\"approved\"\\s*:\\s*true\\b");
            bool initialize = false;
            lock (subscriptionsLock)
            {
                if (approved)
                {
                    approvedSources.Add(sourceKey);
                    if (IsBrokerConnected(account))
                        initialize = initializedSources.Add(sourceKey);
                    else
                        initializedSources.Remove(sourceKey);
                }
                else if (received || error == "authentication_required" || error == "source_disconnected")
                {
                    approvedSources.Remove(sourceKey);
                    initializedSources.Remove(sourceKey);
                }
            }
            if (initialize)
            {
                ReplayCurrentSession(account);
                SendAccountSnapshot(account, true);
            }
            else if (approved)
                SendAccountSnapshot(account, false);
        }

        private void Heartbeat()
        {
            if (Interlocked.Exchange(ref heartbeatRunning, 1) != 0)
                return;
            try
            {
                SubscribeExistingAccounts();
                int pending;
                int legacyPending;
                string failure;
                DateTime failureAt;
                DateTime attemptAt;
                int reconciliation;
                lock (queueLock)
                {
                    pending = File.Exists(BridgeConfig.QueuePath) ? File.ReadAllLines(BridgeConfig.QueuePath).Length : 0;
                    legacyPending = File.Exists(BridgeConfig.LegacyQueuePath) ? File.ReadAllLines(BridgeConfig.LegacyQueuePath).Length : 0;
                    failure = lastFailureCode;
                    failureAt = lastFailureUtc;
                    attemptAt = lastAttemptUtc;
                    reconciliation = Directory.Exists(BridgeConfig.ReconciliationPath)
                        ? Directory.GetFiles(BridgeConfig.ReconciliationPath, "*.record").Length : 0;
                }
                string payload = "{" + JsonNumber("pending_uploads", pending) + "," +
                    JsonNumber("legacy_pending_uploads", legacyPending) + "," +
                    JsonNumber("reconciliation_records", reconciliation) + "," +
                    (attemptAt == DateTime.MinValue ? "\"last_attempted_upload_at\":null" : JsonPair("last_attempted_upload_at", attemptAt.ToString("O", CultureInfo.InvariantCulture))) + "," +
                    (failure == null ? "\"last_failure_code\":null" : JsonPair("last_failure_code", failure)) + "," +
                    (failureAt == DateTime.MinValue ? "\"last_failure_at\":null" : JsonPair("last_failure_at", failureAt.ToString("O", CultureInfo.InvariantCulture))) + "}";
                bool retryable;
                string error;
                if (PostJson("/broker-bridge/heartbeat", payload, out retryable, out error))
                {
                    Account[] accounts;
                    lock (subscriptionsLock)
                        accounts = subscribedAccounts.ToArray();
                    foreach (Account account in accounts)
                        DiscoverAccount(account);
                    FlushQueue();
                    FlushLegacyQueue();
                }
                else
                {
                    if (error == "authentication_required" || error == "source_disconnected")
                        lock (subscriptionsLock) { approvedSources.Clear(); initializedSources.Clear(); }
                    Write("HEARTBEAT_ERROR|" + error);
                }
            }
            finally { Interlocked.Exchange(ref heartbeatRunning, 0); }
        }

        private void SendAccountSnapshot(Account account, bool force)
        {
            string sourceNamespace = SourceNamespace(account);
            if (sourceNamespace == null || !IsApproved(account, sourceNamespace) || !IsBrokerConnected(account))
                return;
            lock (snapshotLock)
            {
                DateTime lastSent = DateTime.MinValue;
                if (!force && lastSnapshotSentUtc.TryGetValue(account, out lastSent) &&
                    DateTime.UtcNow - lastSent < TimeSpan.FromSeconds(15))
                    return;

                string cash = SafeAccountValue(account, AccountItem.CashValue);
                string net = SafeAccountValue(account, AccountItem.NetLiquidation);
                string realized = SafeAccountValue(account, AccountItem.RealizedProfitLoss);
                string unrealized = SafeAccountValue(account, AccountItem.UnrealizedProfitLoss);
                string fingerprint = cash + "|" + net + "|" + realized + "|" + unrealized;
                string previous;
                if (!force && lastSnapshotFingerprint.TryGetValue(account, out previous) && fingerprint == previous
                    && DateTime.UtcNow - lastSent < TimeSpan.FromMinutes(3))
                    return;

                string json = "{" +
                    JsonPair("source_namespace", sourceNamespace) + "," +
                    JsonPair("source_account_name", account.Name) + "," +
                    JsonPair("captured_at", DateTime.UtcNow.ToString("O", CultureInfo.InvariantCulture)) + "," +
                    JsonNullableNumber("cash_value", cash) + "," +
                    JsonNullableNumber("net_liquidation", net) + "," +
                    JsonNullableNumber("realized_pnl", realized) + "," +
                    JsonNullableNumber("unrealized_pnl", unrealized) +
                "}";
                bool retryable;
                string error;
                if (PostJson("/broker-bridge/account-snapshot", json, out retryable, out error))
                {
                    lastSnapshotSentUtc[account] = DateTime.UtcNow;
                    lastSnapshotFingerprint[account] = fingerprint;
                }
                else
                    RecordFailure(error);
            }
        }

        private string SafeAccountValue(Account account, AccountItem item)
        {
            try
            {
                double value = account.Get(item, Currency.UsDollar);
                if (double.IsNaN(value) || double.IsInfinity(value))
                    return null;
                return value.ToString("0.########", CultureInfo.InvariantCulture);
            }
            catch
            {
                return null;
            }
        }

        private bool PostJson(string path, string json, out bool retryable, out string error)
        {
            string response;
            return PostJson(path, json, out retryable, out error, out response);
        }

        private static string ReadResponse(HttpWebResponse response)
        {
            using (var reader = new StreamReader(response.GetResponseStream()))
            {
                var buffer = new char[4096];
                int length = reader.ReadBlock(buffer, 0, buffer.Length);
                return new string(buffer, 0, length);
            }
        }

        private bool PostJson(string path, string json, out bool retryable, out string error, out string body)
        {
            retryable = true;
            error = "unknown";
            body = "";
            try
            {
                string url = config.ApiBase.TrimEnd('/') + path;
                HttpWebRequest request = (HttpWebRequest)WebRequest.Create(url);
                request.Method = "POST";
                request.ContentType = "application/json";
                request.Accept = "application/json";
                request.Timeout = 10000;
                request.ReadWriteTimeout = 10000;
                request.AllowAutoRedirect = false;
                request.Headers[HttpRequestHeader.Authorization] = "Bearer " + config.BridgeToken;
                byte[] data = Encoding.UTF8.GetBytes(json);
                request.ContentLength = data.Length;
                using (Stream stream = request.GetRequestStream())
                    stream.Write(data, 0, data.Length);
                using (HttpWebResponse response = (HttpWebResponse)request.GetResponse())
                {
                    int code = (int)response.StatusCode;
                    body = ReadResponse(response);
                    if (code >= 200 && code < 300)
                    {
                        if (path == "/broker-bridge/executions" &&
                            !Regex.IsMatch(body, "\"id\"\\s*:\\s*\"[0-9a-fA-F-]{36}\""))
                        {
                            error = "acknowledgment_unverified";
                            return false;
                        }
                        error = Regex.IsMatch(body, "\"duplicate\"\\s*:\\s*true\\b")
                            ? "duplicate_acknowledged" : "delivered";
                        return true;
                    }
                    retryable = code >= 500;
                    error = "HTTP " + code.ToString(CultureInfo.InvariantCulture);
                    return false;
                }
            }
            catch (WebException ex)
            {
                HttpWebResponse response = ex.Response as HttpWebResponse;
                if (response != null)
                {
                    using (response)
                    {
                        int code = (int)response.StatusCode;
                        retryable = code >= 500 || code == 408 || code == 429;
                        error = code == 401 ? "authentication_required"
                            : code == 429 ? "rate_limited"
                            : code >= 500 ? "backend_unavailable"
                            : code == 408 ? "network_failure"
                            : code == 422 ? "invalid_payload" : "unexpected_response";
                        try
                        {
                            var match = Regex.Match(ReadResponse(response),
                                "\"code\"\\s*:\\s*\"(source_pending|source_disconnected|source_mismatch|execution_conflict|replay_batch_incomplete|replay_batch_inactive)\"");
                            if (match.Success)
                                error = match.Groups[1].Value;
                        }
                        catch (IOException) { }
                        catch (WebException) { }
                        if (code == 429)
                        {
                            string retryAfter = response.Headers["Retry-After"];
                            DateTime next = DateTime.UtcNow.AddMinutes(1);
                            int delay;
                            DateTime absolute;
                            if (int.TryParse(retryAfter, NumberStyles.None, CultureInfo.InvariantCulture, out delay))
                                next = DateTime.UtcNow.AddSeconds(Math.Max(1, Math.Min(delay, 3600)));
                            else if (DateTime.TryParse(retryAfter, CultureInfo.InvariantCulture, DateTimeStyles.AdjustToUniversal, out absolute))
                                next = absolute < DateTime.UtcNow.AddHours(1) ? absolute : DateTime.UtcNow.AddHours(1);
                            try
                            {
                                WriteDurable(Path.Combine(BridgeConfig.RetryPath, "rate-limit"),
                                    next.ToString("O", CultureInfo.InvariantCulture));
                            }
                            catch (IOException) { }
                        }
                    }
                }
                else
                {
                    retryable = true;
                    error = "network_failure";
                }
                return false;
            }
            catch (Exception)
            {
                retryable = true;
                error = "delivery_error";
                return false;
            }
        }

        private void QueueExecution(string json, string sourceKey)
        {
            lock (queueLock)
            {
                Directory.CreateDirectory(BridgeConfig.DataDirectory);
                string line = Convert.ToBase64String(Encoding.UTF8.GetBytes(sourceKey)) + "." +
                    Convert.ToBase64String(Encoding.UTF8.GetBytes(json));
                if (File.Exists(BridgeConfig.QueuePath) && File.ReadAllLines(BridgeConfig.QueuePath).Contains(line))
                    return;
                using (var stream = new FileStream(BridgeConfig.QueuePath, FileMode.Append, FileAccess.Write, FileShare.Read))
                {
                    byte[] bytes = Encoding.UTF8.GetBytes(line + Environment.NewLine);
                    stream.Write(bytes, 0, bytes.Length);
                    stream.Flush(true);
                }
            }
        }

        private static string RecordId(string value)
        {
            using (var sha = SHA256.Create())
                return BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(value))).Replace("-", "");
        }

        private static void WriteDurable(string path, string value)
        {
            WriteDurable(path, Encoding.UTF8.GetBytes(value));
        }

        private static void WriteDurable(string path, byte[] bytes)
        {
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            string temporary = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
            using (var stream = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                stream.Write(bytes, 0, bytes.Length);
                stream.Flush(true);
            }
            if (File.Exists(path))
                File.Replace(temporary, path, null);
            else
                File.Move(temporary, path);
        }

        private static void PreserveForReview(string line, string recordId, string code)
        {
            string target = Path.Combine(BridgeConfig.ReconciliationPath, recordId + ".record");
            if (!File.Exists(target))
                WriteDurable(target, code + "\n" + DateTime.UtcNow.ToString("O", CultureInfo.InvariantCulture) + "\n" + line);
        }

        private static string ReplayPath(string sourceKey)
        {
            return Path.Combine(BridgeConfig.ReplayPath, RecordId(sourceKey) + ".batch");
        }

        private static void SaveReplayBatch(string sourceKey, PendingReplayBatch batch)
        {
            WriteDurable(ReplayPath(sourceKey), sourceKey + "\n" + batch.BatchId + "\n" + batch.Json);
        }

        private void LoadPendingReplayBatches()
        {
            if (!Directory.Exists(BridgeConfig.ReplayPath))
                return;
            foreach (string path in Directory.GetFiles(BridgeConfig.ReplayPath, "*.batch"))
            {
                string[] content = File.ReadAllLines(path);
                Guid batchId;
                if (content.Length == 3 && Guid.TryParse(content[1], out batchId) &&
                    content[0].StartsWith(config.InstallationId + "|", StringComparison.Ordinal) &&
                    string.Equals(path, ReplayPath(content[0]), StringComparison.OrdinalIgnoreCase))
                    pendingReplayBatches[content[0]] = new PendingReplayBatch(content[1], content[2], new string[0]);
            }
        }

        private void FlushQueue()
        {
            if (Interlocked.Exchange(ref queueFlushRunning, 1) != 0)
                return;
            try
            {
                string[] lines;
                lock (queueLock)
                {
                    lines = File.Exists(BridgeConfig.QueuePath)
                        ? File.ReadAllLines(BridgeConfig.QueuePath)
                        : new string[0];
                    string original = Path.Combine(BridgeConfig.ReconciliationPath, "bridge-queue-v2.original.txt");
                    if (lines.Length > 0 && !File.Exists(original))
                        WriteDurable(original, File.ReadAllBytes(BridgeConfig.QueuePath));
                }

                var acknowledged = new HashSet<string>(StringComparer.Ordinal);
                int delivered = 0;
                int duplicate = 0;
                int attempted = 0;
                foreach (string line in lines)
                {
                    if (attempted >= 25)
                        break;
                    if (string.IsNullOrWhiteSpace(line) || acknowledged.Contains(line))
                        continue;
                    string recordId = RecordId(line);
                    string retryPath = Path.Combine(BridgeConfig.RetryPath, recordId + ".retry");
                    if (File.Exists(Path.Combine(BridgeConfig.ReconciliationPath, recordId + ".record")))
                    {
                        acknowledged.Add(line);
                        continue;
                    }

                    string sourceKey;
                    string json;
                    try
                    {
                        string[] parts = line.Trim().Split(new char[] { '.' }, 2);
                        if (parts.Length != 2)
                            throw new FormatException();
                        sourceKey = Encoding.UTF8.GetString(Convert.FromBase64String(parts[0]));
                        json = Encoding.UTF8.GetString(Convert.FromBase64String(parts[1]));
                    }
                    catch (FormatException)
                    {
                        PreserveForReview(line, recordId, "invalid_queue_record");
                        acknowledged.Add(line);
                        continue;
                    }

                    if (!sourceKey.StartsWith(config.InstallationId + "|", StringComparison.Ordinal))
                    {
                        PreserveForReview(line, recordId, "foreign_installation");
                        acknowledged.Add(line);
                        continue;
                    }
                    string[] identity = sourceKey.Split(new[] { '|' }, 3);
                    if (identity.Length != 3 || string.IsNullOrWhiteSpace(identity[1]) ||
                        !json.Contains(JsonPair("source_namespace", identity[1])) ||
                        !json.Contains(JsonPair("source_account_name", identity[2])))
                    {
                        PreserveForReview(line, recordId, "source_identity_unverified");
                        acknowledged.Add(line);
                        continue;
                    }
                    lock (subscriptionsLock)
                        if (!approvedSources.Contains(sourceKey))
                            continue;
                    DateTime retryAfter;
                    int failures = 0;
                    string[] retry = File.Exists(retryPath) ? File.ReadAllLines(retryPath) : new string[0];
                    if (retry.Length >= 2 && DateTime.TryParse(retry[0], CultureInfo.InvariantCulture,
                        DateTimeStyles.RoundtripKind, out retryAfter) && DateTime.UtcNow < retryAfter)
                        continue;
                    if (retry.Length >= 2)
                        int.TryParse(retry[1], out failures);
                    string limitPath = Path.Combine(BridgeConfig.RetryPath, "rate-limit");
                    DateTime resumeAt;
                    if (File.Exists(limitPath) && DateTime.TryParse(File.ReadAllText(limitPath), CultureInfo.InvariantCulture,
                        DateTimeStyles.RoundtripKind, out resumeAt) && DateTime.UtcNow < resumeAt)
                        break;

                    attempted++;
                    lock (queueLock)
                        lastAttemptUtc = DateTime.UtcNow;
                    bool retryable;
                    string error;
                    if (PostJson("/broker-bridge/executions", json, out retryable, out error))
                    {
                        acknowledged.Add(line);
                        delivered++;
                        if (error == "duplicate_acknowledged")
                            duplicate++;
                        File.Delete(retryPath);
                        continue;
                    }

                    DateTime failedAt = DateTime.UtcNow;
                    if (error == "execution_conflict" || error == "source_mismatch" || error == "invalid_payload")
                    {
                        PreserveForReview(line, recordId, error);
                        acknowledged.Add(line);
                        File.Delete(retryPath);
                    }
                    else
                    {
                        failures = Math.Max(1, Math.Min(failures + 1, 5));
                        int seconds = Math.Min(300, 30 * (1 << (failures - 1)));
                        WriteDurable(retryPath, failedAt.AddSeconds(seconds).ToString("O", CultureInfo.InvariantCulture)
                            + "\n" + failures.ToString(CultureInfo.InvariantCulture) + "\n" + error);
                    }
                    if (error == "source_pending" || error == "source_disconnected" || error == "authentication_required")
                        lock (subscriptionsLock)
                        {
                            approvedSources.Remove(sourceKey);
                            initializedSources.Remove(sourceKey);
                        }
                    lock (queueLock)
                    {
                        lastFailureCode = error;
                        lastFailureUtc = failedAt;
                    }
                    if (error == "rate_limited" || error == "authentication_required")
                        break;
                }

                if (acknowledged.Count > 0)
                {
                    // Live callbacks may have appended fills while HTTP was in flight.
                    lock (queueLock)
                    {
                        string[] remaining = File.ReadAllLines(BridgeConfig.QueuePath)
                            .Where(line => !acknowledged.Contains(line)).ToArray();
                        if (remaining.Length == 0)
                            File.Delete(BridgeConfig.QueuePath);
                        else
                        {
                            WriteDurable(BridgeConfig.QueuePath, string.Join(Environment.NewLine, remaining) + Environment.NewLine);
                        }
                    }
                    Write("QUEUE_FLUSHED|delivered=" + delivered.ToString(CultureInfo.InvariantCulture)
                        + "|duplicates=" + duplicate.ToString(CultureInfo.InvariantCulture)
                        + "|preserved_for_review=" + (acknowledged.Count - delivered).ToString(CultureInfo.InvariantCulture));
                }
                TryCompleteReplayBatches();
            }
            catch (IOException)
            {
                lock (queueLock)
                {
                    lastFailureCode = "queue_io_failure";
                    lastFailureUtc = DateTime.UtcNow;
                }
            }
            finally { Interlocked.Exchange(ref queueFlushRunning, 0); }
        }

        private void TryCompleteReplayBatches()
        {
            KeyValuePair<string, PendingReplayBatch>[] batches;
            lock (queueLock)
                batches = pendingReplayBatches.ToArray();
            foreach (KeyValuePair<string, PendingReplayBatch> item in batches)
            {
                lock (subscriptionsLock)
                    if (!approvedSources.Contains(item.Key))
                        continue;
                if (HasQueuedSourceItems(item.Key))
                    continue;
                bool retryable;
                string error;
                if (!PostJson("/broker-bridge/execution-batches/complete", item.Value.Json,
                    out retryable, out error))
                {
                    RecordFailure(error);
                    continue;
                }
                lock (queueLock)
                {
                    PendingReplayBatch current;
                    if (pendingReplayBatches.TryGetValue(item.Key, out current) &&
                        current.BatchId == item.Value.BatchId)
                    {
                        File.Delete(ReplayPath(item.Key));
                        pendingReplayBatches.Remove(item.Key);
                    }
                }
                Write("SESSION_REPLAY_COMPLETE|batch=" + item.Value.BatchId +
                    "|fills=" + item.Value.ExpectedExecutionIds.Length.ToString(CultureInfo.InvariantCulture));
            }
        }

        private bool HasQueuedSourceItems(string sourceKey)
        {
            lock (queueLock)
            {
                if (!File.Exists(BridgeConfig.QueuePath))
                    return false;
                foreach (string line in File.ReadAllLines(BridgeConfig.QueuePath))
                {
                    try
                    {
                        string encodedKey = line.Trim().Split(new char[] { '.' }, 2)[0];
                        string queuedKey = Encoding.UTF8.GetString(Convert.FromBase64String(encodedKey));
                        if (string.Equals(queuedKey, sourceKey, StringComparison.Ordinal))
                            return true;
                    }
                    catch { return true; }
                }
                return false;
            }
        }

        private string ExecutionBatchJson(string sourceNamespace, string accountName,
            string batchId, string[] expectedExecutionIds)
        {
            return "{" + JsonPair("source_namespace", sourceNamespace) + "," +
                JsonPair("source_account_name", accountName) + "," +
                JsonPair("batch_id", batchId) + "," +
                "\"expected_execution_ids\":" + JsonArray(expectedExecutionIds) + "}";
        }

        private static string ExternalExecutionId(Execution execution)
        {
            string executionId = execution.ExecutionId;
            if (string.IsNullOrWhiteSpace(executionId))
                executionId = "nt-" + execution.OrderId + "-" +
                    execution.Time.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture);
            return executionId;
        }

        private void FlushLegacyQueue()
        {
            // Old files have no connection namespace. Only the original single-account
            // token can submit them. Leave the file intact if a new installation key is used.
            if (string.IsNullOrWhiteSpace(config.AccountName))
                return;
            lock (queueLock)
            {
                if (!File.Exists(BridgeConfig.LegacyQueuePath))
                    return;
                string[] lines = File.ReadAllLines(BridgeConfig.LegacyQueuePath);
                List<string> remaining = new List<string>();
                for (int index = 0; index < lines.Length; index++)
                {
                    string line = lines[index];
                    if (string.IsNullOrWhiteSpace(line))
                        continue;
                    string json;
                    try { json = Encoding.UTF8.GetString(Convert.FromBase64String(line.Trim())); }
                    catch { remaining.Add(line); continue; }
                    if (!json.Contains(JsonPair("ninjatrader_account", config.AccountName)))
                    {
                        remaining.Add(line);
                        continue;
                    }
                    bool retryable;
                    string error;
                    if (!PostJson("/broker-bridge/executions", json, out retryable, out error))
                    {
                        remaining.Add(line);
                        lastFailureCode = error;
                        lastFailureUtc = DateTime.UtcNow;
                    }
                    if (index >= 24)
                    {
                        remaining.AddRange(lines.Skip(index + 1).Where(value => !string.IsNullOrWhiteSpace(value)));
                        break;
                    }
                }
                if (remaining.Count == 0)
                    File.Delete(BridgeConfig.LegacyQueuePath);
                else
                {
                    string temporary = BridgeConfig.LegacyQueuePath + ".tmp";
                    File.WriteAllLines(temporary, remaining.ToArray());
                    File.Replace(temporary, BridgeConfig.LegacyQueuePath, null);
                }
            }
        }

        private static string NormalizeSide(Execution execution)
        {
            string action = execution.Order != null ? execution.Order.OrderAction.ToString() : execution.MarketPosition.ToString();
            if (action.Equals("Buy", StringComparison.OrdinalIgnoreCase) || action.Equals("BuyToCover", StringComparison.OrdinalIgnoreCase) || action.Equals("Long", StringComparison.OrdinalIgnoreCase))
                return "buy";
            if (action.Equals("Sell", StringComparison.OrdinalIgnoreCase) || action.Equals("SellShort", StringComparison.OrdinalIgnoreCase) || action.Equals("Short", StringComparison.OrdinalIgnoreCase))
                return "sell";
            return null;
        }

        private static string JsonPair(string key, string value)
        {
            return "\"" + JsonEscape(key) + "\":\"" + JsonEscape(value ?? "") + "\"";
        }

        private static string JsonArray(IEnumerable<string> values)
        {
            return "[" + string.Join(",", values.Select(value => "\"" + JsonEscape(value) + "\"")) + "]";
        }

        private static string JsonNumber(string key, decimal value)
        {
            return "\"" + JsonEscape(key) + "\":" + value.ToString(CultureInfo.InvariantCulture);
        }

        private static string JsonNullableNumber(string key, string value)
        {
            return "\"" + JsonEscape(key) + "\":" + (string.IsNullOrWhiteSpace(value) ? "null" : value);
        }

        private static string JsonEscape(string value)
        {
            if (value == null)
                return "";
            return value.Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\r", "\\r").Replace("\n", "\\n");
        }

        private void StopBridge()
        {
            if (heartbeatTimer != null)
            {
                heartbeatTimer.Dispose();
                heartbeatTimer = null;
            }
            Account.AccountStatusUpdate -= OnAccountStatusUpdate;
            lock (subscriptionsLock)
            {
                foreach (Account account in subscribedAccounts.ToArray())
                {
                    try
                    {
                        account.ExecutionUpdate -= OnExecutionUpdate;
                        account.AccountItemUpdate -= OnAccountItemUpdate;
                    }
                    catch { }
                }
                subscribedAccounts.Clear();
                sourceNamespaces.Clear();
            }
            lock (snapshotLock) { lastSnapshotSentUtc.Clear(); lastSnapshotFingerprint.Clear(); }
            started = false;
            Write("STOPPED|subscriptions removed");
        }

        private static void Write(string message)
        {
            NinjaTrader.Code.Output.Process("JournalMeBridge|" + message, PrintTo.OutputTab1);
        }

        private sealed class PendingReplayBatch
        {
            public string Json { get; private set; }
            public string BatchId { get; private set; }
            public string[] ExpectedExecutionIds { get; private set; }

            public PendingReplayBatch(string batchId, string json, string[] expectedExecutionIds)
            {
                BatchId = batchId;
                Json = json;
                ExpectedExecutionIds = expectedExecutionIds;
            }
        }

        private sealed class BridgeConfig
        {
            public string ApiBase { get; private set; }
            public string BridgeToken { get; private set; }
            public string AccountName { get; private set; }
            public string InstallationId
            {
                get
                {
                    string[] parts = (BridgeToken ?? "").Split('.');
                    return parts.Length == 3 && parts[0] == "jmbrg" ? parts[1] : "";
                }
            }
            public bool IsConfigured { get { return !string.IsNullOrWhiteSpace(ApiBase) && !string.IsNullOrWhiteSpace(InstallationId); } }

            public static string DataDirectory { get { return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments), "JournalMe"); } }
            public static string ConfigPath { get { return Path.Combine(DataDirectory, "bridge.conf"); } }
            public static string QueuePath { get { return Path.Combine(DataDirectory, "bridge-queue-v2.txt"); } }
            public static string RetryPath { get { return Path.Combine(DataDirectory, "bridge-retry"); } }
            public static string ReplayPath { get { return Path.Combine(DataDirectory, "bridge-replay"); } }
            public static string ReconciliationPath { get { return Path.Combine(DataDirectory, "bridge-reconciliation"); } }
            public static string LegacyQueuePath { get { return Path.Combine(DataDirectory, "bridge-queue.txt"); } }

            public static BridgeConfig Load()
            {
                BridgeConfig result = new BridgeConfig();
                if (!File.Exists(ConfigPath))
                    return result;
                foreach (string raw in File.ReadAllLines(ConfigPath))
                {
                    string line = raw.Trim().TrimStart('\uFEFF');
                    if (line.Length == 0 || line.StartsWith("#"))
                        continue;
                    int index = line.IndexOf('=');
                    if (index <= 0)
                        continue;
                    string key = line.Substring(0, index).Trim().ToLowerInvariant();
                    string value = line.Substring(index + 1).Trim();
                    if (key == "api_base") result.ApiBase = value.TrimEnd('/');
                    else if (key == "bridge_token") result.BridgeToken = value;
                    else if (key == "account_name") result.AccountName = value;
                }
                return result;
            }
        }
    }
}
