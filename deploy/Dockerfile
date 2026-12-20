# Build the official signalapp/Signal-Server from a pinned upstream commit.
# No unofficial forks or binaries are used.
FROM eclipse-temurin:27-jdk-resolute AS build

ARG SIGNAL_SERVER_COMMIT=6bfe101c7d9548995cde436e4c689a349d477f7b

RUN printf '%s\n' \
      'Types: deb' \
      'URIs: http://archive.ubuntu.com/ubuntu/' \
      'Suites: resolute resolute-updates' \
      'Components: main restricted' \
      'Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg' \
      '' \
      'Types: deb' \
      'URIs: http://security.ubuntu.com/ubuntu/' \
      'Suites: resolute-security' \
      'Components: main restricted' \
      'Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg' \
      > /etc/apt/sources.list.d/ubuntu.sources \
    && apt-get update -o Acquire::Retries=1 -o Acquire::http::Timeout=20 \
    && apt-get install -y --no-install-recommends ca-certificates curl git unzip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src

COPY . /src

RUN git merge-base --is-ancestor "${SIGNAL_SERVER_COMMIT}" HEAD

RUN --mount=type=cache,target=/root/.m2 \
    mkdir -p /root/.m2/repository \
    && if [ -d /src/deploy/m2 ] && [ ! -f /root/.m2/repository/org/signal/libsignal-server/0.109.1/libsignal-server-0.109.1.jar ]; then rm -rf /root/.m2/repository/org/signal/libsignal-server/0.109.1 && cp -a /src/deploy/m2/. /root/.m2/repository/; fi \
    && printf '%s\n' '<settings><mirrors><mirror><id>aliyun</id><mirrorOf>central</mirrorOf><url>https://maven.aliyun.com/repository/public</url></mirror></mirrors></settings>' > /root/.m2/settings.xml \
    && sed -i 's/\r$//' mvnw .mvn/wrapper/maven-wrapper.properties \
    && find /root/.m2/repository -name '_remote.repositories' -delete \
    && find /root/.m2/repository/org/signal -name '*.lastUpdated' -delete \
    && ./mvnw -B -Pexclude-spam-filter -pl service -am package -DskipTests \
    && set -eu \
    && main_jar="$(find service/target -maxdepth 1 -name 'TextSecureServer-*.jar' ! -name '*-tests.jar' ! -name 'original-*' | head -n 1)" \
    && test_jar="$(find service/target -maxdepth 1 -name 'TextSecureServer-*-tests.jar' | head -n 1)" \
    && test -n "$main_jar" \
    && test -n "$test_jar" \
    && mkdir -p /out \
    && cp "$main_jar" /out/signal-server.jar \
    && cp "$test_jar" /out/signal-server-tests.jar \
    && test -f service/target/jib-extra/usr/lib/libfdb_c.so \
    && cp service/target/jib-extra/usr/lib/libfdb_c.so /out/libfdb_c.so

FROM eclipse-temurin:27-jre-resolute@sha256:77d7c68160187e019386a0f8e25adf8738eb7aa176b4dddfe8f3ec786449065d

WORKDIR /app

COPY --from=build /out/signal-server.jar /app/signal-server.jar
COPY --from=build /out/signal-server-tests.jar /app/signal-server-tests.jar
COPY --from=build /out/libfdb_c.so /usr/lib/libfdb_c.so
COPY deploy/docker-entrypoint.sh /usr/local/bin/signal-server-entrypoint

RUN chmod 0755 /usr/local/bin/signal-server-entrypoint \
    && ldconfig

ENV LD_LIBRARY_PATH=/usr/lib

EXPOSE 8080 50051

ENTRYPOINT ["/usr/local/bin/signal-server-entrypoint"]
