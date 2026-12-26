#include "workbenchconfigdialog.h"
#include "pythonruntime.h"

#include <QDialogButtonBox>
#include <QDir>
#include <QFile>
#include <QFileDialog>
#include <QFormLayout>
#include <QHBoxLayout>
#include <QJsonDocument>
#include <QLabel>
#include <QLineEdit>
#include <QProcess>
#include <QPushButton>
#include <QTabWidget>
#include <QTemporaryDir>
#include <QVBoxLayout>

namespace {

QJsonObject configError(const QString &message)
{
    return {{QStringLiteral("ok"), false}, {QStringLiteral("error"), message}};
}

QJsonObject configRequest(const QString &python, const QString &root, const QString &action,
                          QJsonObject request = {})
{
    if (python.isEmpty() || root.isEmpty())
        return configError(QObject::tr("请先选择 Python 程序和业务目录。"));

    const QTemporaryDir temporary;
    const QString worker = temporary.filePath(QStringLiteral("workbench_config.py"));
    if (!temporary.isValid() || !QFile::copy(QStringLiteral(":/app/workbench_config.py"), worker))
        return configError(QObject::tr("无法准备账号配置程序。"));

    QProcess process;
    process.setWorkingDirectory(root);
    process.start(python, pythonCommand({worker, action, QStringLiteral("--request"), QStringLiteral("-")}));
    if (!process.waitForStarted(3000))
        return configError(QObject::tr("无法启动账号配置程序。请检查工作环境。"));

    request.insert(QStringLiteral("root"), root);
    process.write(QJsonDocument(request).toJson(QJsonDocument::Compact));
    process.closeWriteChannel();
    if (!process.waitForFinished(6000)) {
        process.kill();
        process.waitForFinished(1000);
        return configError(QObject::tr("读取或写入本地配置超时。"));
    }

    const QJsonObject result = QJsonDocument::fromJson(process.readAllStandardOutput()).object();
    if (!result.contains(QStringLiteral("ok")))
        return configError(QObject::tr("未收到账号配置结果。请检查 Python 是否已安装 PyYAML。"));
    return result;
}

QLabel *plainLabel(const QString &text)
{
    auto *label = new QLabel(text);
    label->setTextFormat(Qt::PlainText);
    label->setWordWrap(true);
    return label;
}

}

QJsonObject WorkbenchConfigDialog::readConfiguration(const QString &python, const QString &root)
{
    return configRequest(python, root, QStringLiteral("inspect"));
}

WorkbenchConfigDialog::WorkbenchConfigDialog(const QString &python, const QString &root,
                                             const QJsonObject &configuration, QWidget *parent)
    : QDialog(parent)
    , python_(python)
    , root_(root)
    , configuration_(configuration)
{
    setWindowTitle(tr("账号与店铺"));
    resize(680, 530);

    auto *layout = new QVBoxLayout(this);
    layout->addWidget(plainLabel(tr("账号配置保存在 %1。已保存的密码可以留空，保存时会沿用。")
                                    .arg(QDir::toNativeSeparators(QDir(root_).filePath(QStringLiteral("config.yaml"))))));

    auto *tabs = new QTabWidget;
    layout->addWidget(tabs, 1);
    const auto addSection = [tabs](const QString &name) {
        auto *page = new QWidget;
        auto *form = new QFormLayout(page);
        form->setFieldGrowthPolicy(QFormLayout::AllNonFixedFieldsGrow);
        tabs->addTab(page, name);
        return form;
    };

    const QString ziniao = QStringLiteral("ziniao");
    auto *ziniaoForm = addSection(tr("紫鸟"));
    addField(ziniaoForm, ziniao, QStringLiteral("company"), tr("企业"));
    addField(ziniaoForm, ziniao, QStringLiteral("username"), tr("账号"));
    addField(ziniaoForm, ziniao, QStringLiteral("password"), tr("密码"), true);
    addField(ziniaoForm, ziniao, QStringLiteral("store_name"), tr("启动店铺"));
    const QString effective = configuration_.value(QStringLiteral("effective_store_name")).toString();
    const QString savedStore = configuration_.value(QStringLiteral("accounts")).toObject()
        .value(ziniao).toObject().value(QStringLiteral("store_name")).toString();
    if (!effective.isEmpty() && !savedStore.isEmpty() && effective != savedStore) {
        ziniaoForm->addRow(plainLabel(tr("当前运行环境指定了店铺「%1」，001 会启动该店铺。").arg(effective)));
    }
    addField(ziniaoForm, ziniao, QStringLiteral("client_path"), tr("紫鸟客户端"), false, true);
    addField(ziniaoForm, ziniao, QStringLiteral("webdriver_path"), tr("WebDriver"), false, true);
    addField(ziniaoForm, ziniao, QStringLiteral("version"), tr("客户端版本"));
    addField(ziniaoForm, ziniao, QStringLiteral("socket_port"), tr("本地服务端口"));

    auto *lingxingForm = addSection(tr("领星"));
    const QString lingxing = QStringLiteral("lingxing");
    addField(lingxingForm, lingxing, QStringLiteral("username"), tr("网页账号"));
    addField(lingxingForm, lingxing, QStringLiteral("password"), tr("网页登录密码"), true);
    lingxingForm->addRow(plainLabel(tr("更新索引时会打开领星网页并使用已保存的账号登录。遇到验证码时，请在浏览器中完成验证。")));

    auto *kjtongForm = addSection(tr("跨境通"));
    const QString kjtong = QStringLiteral("kjtong");
    addField(kjtongForm, kjtong, QStringLiteral("username"), tr("账号"));
    addField(kjtongForm, kjtong, QStringLiteral("password"), tr("密码"), true);

    status_ = plainLabel(configuration_.value(QStringLiteral("error")).toString());
    status_->setObjectName(QStringLiteral("workbenchConfigStatus"));
    if (configuration_.value(QStringLiteral("ok")).toBool() && !configuration_.value(QStringLiteral("exists")).toBool())
        status_->setText(tr("当前业务目录还没有配置文件。首次保存时会创建。"));
    layout->addWidget(status_);

    auto *buttons = new QDialogButtonBox;
    auto *saveButton = buttons->addButton(tr("保存配置"), QDialogButtonBox::AcceptRole);
    buttons->addButton(tr("取消"), QDialogButtonBox::RejectRole);
    saveButton->setObjectName(QStringLiteral("saveWorkbenchConfigButton"));
    saveButton->setEnabled(configuration_.value(QStringLiteral("ok")).toBool());
    connect(buttons, &QDialogButtonBox::accepted, this, &WorkbenchConfigDialog::save);
    connect(buttons, &QDialogButtonBox::rejected, this, &QDialog::reject);
    layout->addWidget(buttons);
}

QJsonObject WorkbenchConfigDialog::configuration() const
{
    return configuration_;
}

void WorkbenchConfigDialog::addField(QFormLayout *form, const QString &section, const QString &key,
                                     const QString &label, bool secret, bool executable)
{
    const QJsonObject accounts = configuration_.value(QStringLiteral("accounts")).toObject();
    const QJsonObject entry = accounts.value(section).toObject();
    auto *edit = new QLineEdit;
    edit->setObjectName(section + QLatin1Char('_') + key);
    edit->setClearButtonEnabled(true);
    if (secret) {
        edit->setEchoMode(QLineEdit::Password);
        if (entry.value(QStringLiteral("has_password")).toBool())
            edit->setPlaceholderText(tr("已保存"));
    } else {
        QString configured = entry.value(key).toVariant().toString();
        if (configured.isEmpty() && section == QStringLiteral("ziniao")) {
            if (key == QStringLiteral("version"))
                configured = QStringLiteral("v6");
            else if (key == QStringLiteral("socket_port"))
                configured = QStringLiteral("16851");
        }
        edit->setText(configured);
        if (key == QStringLiteral("store_name"))
            edit->setPlaceholderText(tr("填写紫鸟中显示的完整店铺名称"));
    }
    fields_.append({section, key, edit});

    if (!executable) {
        form->addRow(label, edit);
        return;
    }

    auto *container = new QWidget;
    auto *row = new QHBoxLayout(container);
    row->setContentsMargins(0, 0, 0, 0);
    row->addWidget(edit, 1);
    auto *browse = new QPushButton(tr("选择…"));
    row->addWidget(browse);
    connect(browse, &QPushButton::clicked, this, [this, edit, label] {
        const QString selected = QFileDialog::getOpenFileName(this, tr("选择%1").arg(label),
                                                              edit->text(), tr("Windows 程序 (*.exe)"));
        if (!selected.isEmpty())
            edit->setText(QDir::toNativeSeparators(selected));
    });
    form->addRow(label, container);
}

void WorkbenchConfigDialog::save()
{
    QJsonObject accounts;
    for (const Field &field : fields_) {
        const QString text = field.edit->text();
        if (text.isEmpty())
            continue;
        QJsonObject entry = accounts.value(field.section).toObject();
        bool isPort = false;
        const int port = field.key == QStringLiteral("socket_port") ? text.toInt(&isPort) : 0;
        entry.insert(field.key, isPort ? QJsonValue(port) : QJsonValue(text));
        accounts.insert(field.section, entry);
    }

    const QJsonObject result = configRequest(python_, root_, QStringLiteral("save"), {
        {QStringLiteral("accounts"), accounts}, {QStringLiteral("revision"), configuration_.value(QStringLiteral("revision"))}
    });
    if (result.value(QStringLiteral("ok")).toBool()) {
        configuration_ = result;
        accept();
    } else {
        status_->setText(result.value(QStringLiteral("error")).toString());
    }
}
