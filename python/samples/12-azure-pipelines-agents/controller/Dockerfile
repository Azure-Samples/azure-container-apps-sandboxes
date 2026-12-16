FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src
COPY Controller.csproj .
RUN dotnet restore
COPY . .
RUN dotnet publish -c Release -o /out --no-restore
FROM ghcr.io/astral-sh/uv:0.9.26 AS uv
FROM mcr.microsoft.com/azure-functions/dotnet-isolated:4-dotnet-isolated10.0
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_PYTHON_PREFERENCE=only-managed
COPY requirements.txt /tmp/requirements.txt
RUN uv python install 3.13 && uv venv --python 3.13 /opt/venv \
 && uv pip install --python /opt/venv/bin/python -r /tmp/requirements.txt
ENV AzureWebJobsScriptRoot=/home/site/wwwroot AzureFunctionsJobHost__Logging__Console__IsEnabled=true FUNCTIONS_WORKER_RUNTIME=dotnet-isolated
COPY --from=build /out /home/site/wwwroot
COPY reconcile.py policy.py ado_auth.py /opt/controller/
