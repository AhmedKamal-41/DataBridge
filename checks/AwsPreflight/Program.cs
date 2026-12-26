// Exercise the actual upload service without making AWS calls or loading credentials.
using Amazon;
using Amazon.Lambda;
using Amazon.Lambda.Model;
using Amazon.Runtime;
using Amazon.S3;
using Amazon.S3.Model;
using DataBridge.Data;
using DataBridge.Interfaces;
using DataBridge.Services;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

var config = new ConfigurationManager();
var services = new ServiceCollection();
services.AddAwsUploadPreflight(config);
if (services.Count != 0) throw new InvalidOperationException("Local mode registered AWS dependencies.");
Console.WriteLine("PASS: disabled by default");

config["Import:AwsPreflight:Enabled"] = "true";
try
{
    services.AddAwsUploadPreflight(config);
    throw new InvalidOperationException("Incomplete AWS configuration was accepted.");
}
catch (InvalidOperationException error) when (error.Message.Contains("Import:AwsPreflight:"))
{
    Console.WriteLine("PASS: missing AWS settings rejected");
}

var settings = new AwsUploadSettings("us-east-1", "test-bucket", "test-validator");
byte[] content = Encoding.UTF8.GetBytes("Email\nprivate@example.test\n");
string digest = Convert.ToHexStringLower(SHA256.HashData(content));
string ok = JsonSerializer.Serialize(new { valid = true, code = "ok", sha256 = digest });

await Check("accepted", ok);
await Check("workbook key", ok, extension: ".xlsx");
await Check("rejected", """{"valid":false,"code":"invalid_csv"}""", ImportErrorType.Invalid);
await Check("mismatched digest", ok.Replace(digest, new string('0', 64)), ImportErrorType.Unavailable);
await Check("malformed response", "private@example.test", ImportErrorType.Unavailable);
await Check("function error", ok, ImportErrorType.Unavailable);
await Check("invoke failure", ok, ImportErrorType.Unavailable);
await Check("upload failure", ok, ImportErrorType.Unavailable);
await Check("cleanup failure", ok);
await Check("rejected workbook", """{"valid":false,"code":"invalid_xlsx"}""", ImportErrorType.Invalid, ".xlsx");
await Check("integrity mismatch", """{"valid":false,"code":"integrity_mismatch"}""", ImportErrorType.Unavailable);
await Check("missing decision", """{"code":"ok"}""", ImportErrorType.Unavailable);
await Check("missing digest", """{"valid":true,"code":"ok"}""", ImportErrorType.Unavailable);

async Task Check(string scenario, string reply, ImportErrorType? expected = null, string extension = ".csv")
{
    var calls = new List<string>();
    using var s3 = new FakeS3(scenario, calls);
    using var lambda = new FakeLambda(scenario, calls, reply);
    var service = new AwsUploadPreflight(s3, lambda, settings, NullLogger<AwsUploadPreflight>.Instance);

    // Run through the real import entry point. In-memory EF checks the handoff, not SQL semantics.
    using var db = new DataBridgeDbContext(new DbContextOptionsBuilder<DataBridgeDbContext>()
        .UseInMemoryDatabase(Guid.NewGuid().ToString()).Options);
    var queue = new RecordingQueue();
    var imports = new ImportService(db, config, queue, service);
    using var file = new MemoryStream(content);

    ImportException? error = null;
    try { await imports.UploadAsync("private-client" + extension.ToUpperInvariant(), file, "test-user"); }
    catch (ImportException exception) { error = exception; }

    void Require(bool condition, string message)
    {
        if (!condition) throw new InvalidOperationException($"{scenario}: {message}");
    }

    Require(error?.ErrorType == expected, $"expected {expected}, received {error?.ErrorType}");
    Require(error?.Message.Contains("private@example.test") != true, "sensitive error returned");
    Require(string.Join(",", calls) == (scenario == "upload failure" ? "put,delete" : "put,invoke,delete"),
        "unexpected call order or missing cleanup");
    Require(s3.Put.BucketName == settings.Bucket && s3.Bytes.SequenceEqual(content), "unexpected upload");
    Require(Regex.IsMatch(s3.Put.Key, @"^incoming/[a-f0-9]{32}" + Regex.Escape(extension) + "$"), "unsafe key");
    Require(s3.Delete.BucketName == settings.Bucket && s3.Delete.Key == s3.Put.Key, "wrong object deleted");
    if (scenario != "upload failure")
    {
        Require(lambda.Request.FunctionName == settings.FunctionName, "wrong function");
        Require(lambda.Request.InvocationType == null || lambda.Request.InvocationType == InvocationType.RequestResponse,
            "expected synchronous invocation");
        using var json = JsonDocument.Parse(lambda.Payload);
        var body = json.RootElement;
        Require(body.EnumerateObject().Count() == 3 && body.GetProperty("key").GetString() == s3.Put.Key &&
            body.GetProperty("size").GetInt32() == content.Length && body.GetProperty("sha256").GetString() == digest,
            "expected only the key, size and digest");
    }
    db.ChangeTracker.Clear();
    if (expected == null)
    {
        var batch = await db.ImportBatches.Include(b => b.File).SingleAsync();
        Require(batch.File!.Content.SequenceEqual(content) && queue.Queued.SequenceEqual([batch.Id]),
            "expected original file and exactly one queued batch");
    }
    else
    {
        Require(queue.Queued.Count == 0 && !await db.ImportBatches.AnyAsync() &&
            !await db.ImportBatchFiles.AnyAsync() && !await db.ImportBatchJobs.AnyAsync(),
            "a rejected upload was staged or queued");
    }
    Console.WriteLine($"PASS: {scenario}");
}

sealed class RecordingQueue : IImportJobQueue
{
    public List<int> Queued { get; } = [];
    public Task EnqueueAsync(int batchId)
    {
        Queued.Add(batchId);
        return Task.CompletedTask;
    }
    public Task RecoverPendingWorkAsync() => throw new NotSupportedException();
}

sealed class FakeS3(string scenario, List<string> calls)
    : AmazonS3Client(new AnonymousAWSCredentials(), RegionEndpoint.USEast1)
{
    public PutObjectRequest Put { get; private set; } = null!;
    public DeleteObjectRequest Delete { get; private set; } = null!;
    public byte[] Bytes { get; private set; } = [];

    public override async Task<PutObjectResponse> PutObjectAsync(PutObjectRequest request, CancellationToken token)
    {
        calls.Add("put");
        Put = request;
        using var copy = new MemoryStream();
        await request.InputStream.CopyToAsync(copy, token);
        Bytes = copy.ToArray();
        if (scenario == "upload failure") throw new AmazonS3Exception("private@example.test");
        return new PutObjectResponse { HttpStatusCode = HttpStatusCode.OK };
    }

    public override Task<DeleteObjectResponse> DeleteObjectAsync(DeleteObjectRequest request, CancellationToken token)
    {
        calls.Add("delete");
        Delete = request;
        if (scenario == "cleanup failure") throw new AmazonS3Exception("private@example.test");
        return Task.FromResult(new DeleteObjectResponse { HttpStatusCode = HttpStatusCode.NoContent });
    }
}

sealed class FakeLambda(string scenario, List<string> calls, string reply)
    : AmazonLambdaClient(new AnonymousAWSCredentials(), RegionEndpoint.USEast1)
{
    public InvokeRequest Request { get; private set; } = null!;
    public byte[] Payload { get; private set; } = [];

    public override Task<InvokeResponse> InvokeAsync(InvokeRequest request, CancellationToken token)
    {
        calls.Add("invoke");
        Request = request;
        Payload = request.PayloadStream.ToArray();
        if (scenario == "invoke failure") throw new AmazonLambdaException("private@example.test");
        var response = new InvokeResponse
        {
            HttpStatusCode = HttpStatusCode.OK,
            StatusCode = 200,
            Payload = new MemoryStream(Encoding.UTF8.GetBytes(reply))
        };
        if (scenario == "function error") response.FunctionError = "Unhandled";
        return Task.FromResult(response);
    }
}
