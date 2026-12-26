using Amazon;
using Amazon.Lambda;
using Amazon.Lambda.Model;
using Amazon.S3;
using Amazon.S3.Model;
using System.Net;
using System.Security.Cryptography;
using System.Text.Json;

namespace DataBridge.Services;

public sealed record AwsUploadSettings(string Region, string Bucket, string FunctionName);

public static class AwsUploadRegistration
{
    public static void AddAwsUploadPreflight(this IServiceCollection services, IConfiguration configuration)
    {
        var section = configuration.GetSection("Import:AwsPreflight");
        if (!section.GetValue<bool>("Enabled"))
        {
            return; // Local mode never constructs an AWS client or looks up credentials.
        }

        string Required(string name) => !string.IsNullOrWhiteSpace(section[name])
            ? section[name]!.Trim()
            : throw new InvalidOperationException($"Import:AwsPreflight:{name} is required when enabled.");

        var settings = new AwsUploadSettings(Required("Region"), Required("Bucket"), Required("FunctionName"));
        var region = RegionEndpoint.GetBySystemName(settings.Region);
        services.AddSingleton(settings);
        services.AddSingleton<IAmazonS3>(_ => new AmazonS3Client(region));
        services.AddSingleton<IAmazonLambda>(_ => new AmazonLambdaClient(region));
        services.AddSingleton<AwsUploadPreflight>();
    }
}

// An optional format check before SQL staging. No original filenames or records in the
// Lambda request, logs or API errors. The request's bytes remain the source of truth.
public sealed class AwsUploadPreflight(IAmazonS3 s3, IAmazonLambda lambda, AwsUploadSettings settings,
    ILogger<AwsUploadPreflight> logger)
{
    private sealed record Decision(bool? Valid, string? Code, string? Sha256);

    public async Task ValidateAsync(string extension, byte[] content, CancellationToken cancellationToken)
    {
        if (extension is not (".csv" or ".xlsx") || content.Length == 0)
        {
            throw new ImportException(ImportErrorType.Invalid, "Upload a nonempty CSV or Excel workbook.");
        }
        if (content.Length > 5 * 1024 * 1024)
        {
            throw new ImportException(ImportErrorType.TooLarge, "AWS upload validation supports files up to 5 MiB.");
        }

        cancellationToken.ThrowIfCancellationRequested();
        string key = $"incoming/{Guid.NewGuid():N}{extension}";
        string sha256 = Convert.ToHexStringLower(SHA256.HashData(content));
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        deadline.CancelAfter(TimeSpan.FromSeconds(40));
        string step = "S3 upload";
        try
        {
            using var data = new MemoryStream(content, writable: false);
            var upload = await s3.PutObjectAsync(new PutObjectRequest
            {
                BucketName = settings.Bucket,
                Key = key,
                InputStream = data,
                ContentType = "application/octet-stream"
            }, deadline.Token);
            if (upload.HttpStatusCode != HttpStatusCode.OK)
            {
                throw new InvalidDataException();
            }

            step = "Lambda invocation";
            var response = await lambda.InvokeAsync(new InvokeRequest
            {
                FunctionName = settings.FunctionName,
                InvocationType = InvocationType.RequestResponse,
                Payload = JsonSerializer.Serialize(new { key, size = content.Length, sha256 })
            }, deadline.Token);

            using var payload = response.Payload;
            if (response.StatusCode != 200 || !string.IsNullOrEmpty(response.FunctionError) || payload == null)
            {
                throw new InvalidDataException();
            }

            step = "Lambda response";
            var result = JsonSerializer.Deserialize<Decision>(payload.ToArray(), JsonSerializerOptions.Web);
            if (result is { Valid: false, Code: "invalid_csv" or "invalid_xlsx" })
            {
                throw new ImportException(ImportErrorType.Invalid,
                    "Check the file format. Upload a UTF-8 CSV or .xlsx workbook with headers and at least one data row.");
            }
            if (result is not { Valid: true, Code: "ok" } || result.Sha256 != sha256)
            {
                throw new InvalidDataException();
            }
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (Exception ex) when (ex is not ImportException)
        {
            logger.LogError("Upload preflight failed at {Step} ({ErrorType}).", step, ex.GetType().Name);
            throw new ImportException(ImportErrorType.Unavailable,
                "File validation is temporarily unavailable. No import was created. Try again later.");
        }
        finally
        {
            // A timed-out PUT may have succeeded. Also attempt deletion after client disconnects.
            using var cleanup = new CancellationTokenSource(TimeSpan.FromSeconds(5));
            try
            {
                await s3.DeleteObjectAsync(new DeleteObjectRequest
                {
                    BucketName = settings.Bucket,
                    Key = key
                }, cleanup.Token);
            }
            catch (Exception ex)
            {
                logger.LogWarning("Temporary upload cleanup failed ({ErrorType}). S3 lifecycle expiration is the fallback.",
                    ex.GetType().Name);
            }
        }
    }
}
