# Build the official signalapp/storage-service from a pinned upstream commit.
# No third-party forks or prebuilt binaries are used.

# Fetch source and Maven distribution in small Alpine stages to avoid relying
# on Ubuntu apt mirrors, which are unreliable behind local network proxies.
FROM alpine/git:latest@sha256:9715cfe170c5ace9f686bf65e325bca30296b8ad7ba20a910e4db2df17a224d5 AS source

ARG STORAGE_SERVICE_COMMIT=0073461a59b9db536ff8f9ff8e79e3bd866acef7

RUN git clone https://github.com/signalapp/storage-service.git /src \
    && cd /src \
    && git checkout --detach "${STORAGE_SERVICE_COMMIT}" \
    && test "$(git rev-parse HEAD)" = "${STORAGE_SERVICE_COMMIT}"

FROM alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f AS maven

ARG MAVEN_VERSION=3.10.2
ARG MAVEN_DIST_SHA256=7d69999d218e025cf1c14691ba748a09706e47999bd505009403cef9d757c2df

RUN wget -q -O /tmp/maven.zip \
      "https://repo.maven.apache.org/maven2/org/apache/maven/apache-maven/${MAVEN_VERSION}/apache-maven-${MAVEN_VERSION}-bin.zip" \
    && echo "${MAVEN_DIST_SHA256}  /tmp/maven.zip" | sha256sum -c - \
    && mkdir -p /opt/maven \
    && busybox unzip -q /tmp/maven.zip -d /opt/maven

FROM eclipse-temurin:27-jdk-resolute@sha256:3240edc68020ae7017f807988f1cae752b5d083879a351c1f28dc6b270a084a2 AS build

ARG MAVEN_VERSION=3.10.2

WORKDIR /src

COPY --from=source /src /src
COPY --from=maven "/opt/maven/apache-maven-${MAVEN_VERSION}" /opt/maven
COPY BigtableInit.java /src/src/main/java/org/signal/storageservice/BigtableInit.java

RUN --mount=type=cache,target=/root/.m2 \
    mkdir -p /root/.m2/repository \
    && printf '%s\n' '<settings><mirrors><mirror><id>aliyun</id><mirrorOf>central</mirrorOf><url>https://maven.aliyun.com/repository/public</url></mirror></mirrors></settings>' > /root/.m2/settings.xml \
    && /opt/maven/bin/mvn -B -DskipTests package \
    && test -d target/classes \
    && test -d target/lib

FROM eclipse-temurin:27-jre-resolute@sha256:77d7c68160187e019386a0f8e25adf8738eb7aa176b4dddfe8f3ec786449065d

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /run/storage \
    && chown app:app /run/storage

WORKDIR /app

COPY --from=build /src/target/classes /app/classes
COPY --from=build /src/target/lib /app/lib
COPY config.yml.template /etc/storage/config.yml.template
COPY entrypoint.sh /usr/local/bin/storage-entrypoint

RUN chmod 0755 /usr/local/bin/storage-entrypoint \
    && chmod 0644 /etc/storage/config.yml.template

USER app

EXPOSE 10080

ENTRYPOINT ["/usr/local/bin/storage-entrypoint"]
